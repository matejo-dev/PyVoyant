"""The Win32 side of the server (pyvoyant.winapi, and host.run_peer's Windows branch),
against real processes of this test's user.

A process started here plays the target: from the base interpreter, since a venv's
python.exe is a launcher whose child is the interpreter (the venv launcher test below).
"""

import asyncio
import os
import subprocess
import sys
import time
from datetime import UTC, datetime

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the Win32 API")

if sys.platform == "win32":
    from pyvoyant import host, winapi
    from pyvoyant.peer import SETUP_FAILED

PYTHON = getattr(sys, "_base_executable", sys.executable)
WAIT = "import sys; sys.stdin.read()"  # runs until its stdin is closed
# The same, saying when its interpreter is loaded: just after the start its modules are
# not, and it reads as no Python yet.
READY = "print('ready', flush=True); import sys; sys.stdin.read()"


@pytest.fixture
def target():
    process = subprocess.Popen([PYTHON, "-S", "-c", READY], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert process.stdout.readline().strip() == b"ready"
    yield process
    process.kill()
    process.wait()


def ticks(pid: int) -> int:
    found = winapi.Processes().start_ticks(pid)
    assert found is not None
    return found


def until(check, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


# --- reading processes -------------------------------------------------------------------------


def test_a_running_interpreter_reads_like_a_linux_one(target):
    processes = winapi.Processes()
    assert target.pid in processes.pids()
    found = processes.read(target.pid)
    assert found is not None
    assert found.pid == target.pid and found.parent_pid == os.getpid()
    assert found.name.lower() == os.path.basename(PYTHON).lower()
    assert found.is_python is True
    assert found.start_ticks == ticks(target.pid)
    assert "sys.stdin.read()" in found.command_line
    assert found.user == processes.read(os.getpid()).user != "unknown"


def test_a_start_time_is_a_wall_clock_time(target):
    shown = winapi.Processes.started_at(ticks(target.pid))
    started = datetime.fromisoformat(shown.replace("Z", "+00:00"))
    assert abs((datetime.now(UTC) - started).total_seconds()) < 60


def test_a_program_that_is_not_python_is_not_marked_python():
    other = subprocess.Popen(
        [os.path.join(os.environ["SYSTEMROOT"], "System32", "findstr.exe"), "x"], stdin=subprocess.PIPE
    )
    try:
        until(lambda: winapi.Processes()._is_python(other.pid) is not None)
        found = winapi.Processes().read(other.pid)
        assert found is not None and found.is_python is False
        with pytest.raises(ValueError, match="does not run a python executable"):
            winapi.interpreter_of(other.pid)
    finally:
        other.kill()
        other.wait()


def test_a_venv_launcher_is_not_python_and_its_child_is(tmp_path):
    subprocess.run([PYTHON, "-m", "venv", "--without-pip", str(tmp_path / "venv")], check=True)
    launcher = subprocess.Popen(
        [str(tmp_path / "venv" / "Scripts" / "python.exe"), "-S", "-c", READY],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        processes = winapi.Processes()
        children: list = []

        def child_found():
            children[:] = [
                found
                for pid in processes.pids()
                if (found := processes.read(pid)) is not None and found.parent_pid == launcher.pid
            ]
            return children

        assert launcher.stdout.readline().strip() == b"ready"  # from the child, the interpreter
        until(child_found)
        assert processes.read(launcher.pid).is_python is False
        assert [found.is_python for found in children] == [True]
    finally:
        launcher.kill()  # ends the launcher; its child sees its stdin close and ends too
        launcher.wait()


def test_a_process_that_has_exited_is_gone_though_a_handle_still_reads_it(target):
    started = ticks(target.pid)
    with winapi.opened(target.pid, started) as handle:
        assert winapi.running(handle)
    keep = winapi.open_handle(target.pid, winapi.PROCESS_QUERY_LIMITED_INFORMATION | winapi.SYNCHRONIZE)
    try:
        target.stdin.close()
        target.wait()
        assert winapi.creation_ticks(keep) == started  # still readable through the handle
        assert not winapi.running(keep)
        assert winapi.Processes().start_ticks(target.pid) is None
        assert winapi.Processes().read(target.pid) is None
        with pytest.raises(winapi.Gone), winapi.opened(target.pid, started):
            pass
    finally:
        winapi.close(keep)


def test_another_start_time_is_another_process(target):
    with pytest.raises(winapi.Gone), winapi.opened(target.pid, ticks(target.pid) + 1):
        pass
    assert not winapi.kill(target.pid, ticks(target.pid) + 1)
    assert target.poll() is None


def test_kill_ends_the_process_it_names(target):
    assert winapi.kill(target.pid, ticks(target.pid))
    assert target.wait(timeout=10) == 1


# --- the attach rule ---------------------------------------------------------------------------


def test_a_process_of_this_user_may_be_attached_to(target):
    assert winapi.attach_refusal(target.pid) is None
    assert winapi.interpreter_of(target.pid).lower() == PYTHON.lower()


def test_a_process_that_cannot_be_opened_is_refused():
    missing = max(winapi.Processes().pids()) + 4000
    assert "cannot be opened by this server" in winapi.attach_refusal(missing)
    with pytest.raises(ValueError, match="cannot be opened"):
        winapi.interpreter_of(missing)


def test_a_process_of_another_user_is_refused():
    # The System process (pid 4) can be named by any user, and is not this server's user.
    refusal = winapi.attach_refusal(4)
    assert refusal is not None and refusal.startswith("debug_attach is refused")


@pytest.mark.parametrize(
    ("program", "expected"),
    [
        (r"C:\Python314\python.exe", True),
        (r"C:\Python314\pythonw.exe", True),
        (r"C:\Python314\PYTHON.EXE", True),
        (r"C:\Python314\python3.14t.exe", True),
        (r"C:\Python314\python_d.exe", True),
        (r"C:\Windows\py.exe", False),
        (r"C:\Python314\Lib\site-packages\win32\pythonservice.exe", False),
        (r"C:\app\server.exe", False),
    ],
)
def test_an_interpreter_is_told_by_its_program_name(program, expected):
    assert winapi.is_interpreter_program(program) is expected


# --- what the server starts --------------------------------------------------------------------


def test_closing_a_job_ends_what_is_in_it():
    async def scenario():
        job = winapi.Job()
        process = await winapi.start_in_job(job, [PYTHON, "-S", "-c", WAIT], stdin=subprocess.PIPE)
        assert process.returncode is None
        job.close()
        job.close()  # a second close does nothing
        # Its stdin is still open: only the job can have ended it.
        return await asyncio.wait_for(process.wait(), 10)

    assert asyncio.run(scenario()) is not None


def test_a_single_process_job_refuses_any_child():
    start_a_child = "import subprocess, sys; subprocess.run([sys.executable, '-c', ''])"

    async def scenario():
        job = winapi.Job(single_process=True)
        try:
            process = await winapi.start_in_job(
                job, [PYTHON, "-S", "-c", start_a_child], stderr=subprocess.PIPE
            )
            _, error = await asyncio.wait_for(process.communicate(), 30)
            return process.returncode, error.decode(errors="replace")
        finally:
            job.close()

    code, error = asyncio.run(scenario())
    # ERROR_NOT_ENOUGH_QUOTA: the job's limit of one active process.
    assert code != 0 and "WinError 1816" in error, error


def test_the_helper_runs_the_targets_own_interpreter(target):
    async def scenario():
        return await host.run_peer(
            target.pid,
            ticks(target.pid),
            ["-I", "-c", "import sys; print(sys.executable)"],
            timeout=30,
            limit=4096,
        )

    done = asyncio.run(scenario())
    assert done.code == 0 and done.err == ""
    assert done.out.strip().lower() == PYTHON.lower()


def test_the_helper_does_not_start_for_a_process_that_has_exited(target):
    started = ticks(target.pid)
    target.stdin.close()
    target.wait()

    done = asyncio.run(host.run_peer(target.pid, started, ["-c", ""], timeout=30, limit=4096))
    assert done.code == SETUP_FAILED
    assert done.err == f"pyvoyant.peer: process {target.pid} has exited\n"


def test_the_helper_does_not_start_for_a_program_that_is_not_python():
    other = subprocess.Popen(
        [os.path.join(os.environ["SYSTEMROOT"], "System32", "findstr.exe"), "x"], stdin=subprocess.PIPE
    )
    try:
        done = asyncio.run(host.run_peer(other.pid, ticks(other.pid), ["-c", ""], timeout=30, limit=4096))
    finally:
        other.kill()
        other.wait()
    assert done.code == SETUP_FAILED
    assert "does not run a python executable" in done.err


def test_the_helpers_own_errors_do_not_reach_the_caller(target):
    done = asyncio.run(
        host.run_peer(
            target.pid,
            ticks(target.pid),
            ["-c", "raise SystemExit('the target says')"],
            timeout=30,
            limit=4096,
        )
    )
    assert done.code == 1 and done.err == ""
