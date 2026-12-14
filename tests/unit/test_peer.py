"""The peer launcher's checks, on proc trees built on disk and through its real entry point.

Switching identity is exercised against real processes in test_peer_switch.py and
tests/integration.
"""

import os
import signal
import subprocess
import sys

import pytest

from pyvoyant import peer
from pyvoyant.peer import (
    SETUP_FAILED,
    SetupFailed,
    credentials,
    interpreter,
    open_process,
    same_user_namespace,
)

from .conftest import add_process


@pytest.fixture
def opened(proc_root):
    descriptors = []

    def open_dir(pid):
        descriptors.append(os.open(proc_root / str(pid), os.O_RDONLY | os.O_DIRECTORY))
        return descriptors[-1]

    yield open_dir
    for descriptor in descriptors:
        os.close(descriptor)


def append_status(base, text):
    path = base / "status"
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")


def test_credentials_are_the_effective_ids_groups_and_capability_sets(proc_root, opened):
    base = add_process(proc_root, 70, uid=1000)
    append_status(base, "Gid:\t1000\t1001\t1000\t1000\nGroups:\t27 100\n")
    append_status(base, "CapPrm:\t00000000a80425fb\nCapBnd:\t000001ffffffffff\n")
    who = credentials(opened(70))
    assert (who.uid, who.gid, who.groups) == (1000, 1001, (27, 100))
    assert (who.permitted, who.bounding) == (0xA80425FB, 0x1FFFFFFFFFF)


def test_unreadable_credentials_are_a_setup_failure(proc_root, opened):
    add_process(proc_root, 71)  # no Gid or capability lines
    with pytest.raises(SetupFailed, match="credentials"):
        credentials(opened(71))
    (add_process(proc_root, 75) / "status").unlink()
    with pytest.raises(SetupFailed, match="credentials"):
        credentials(opened(75))


@pytest.mark.parametrize("name", ["python", "python3", "python3.14", "python3.14t"])
def test_a_python_executable_is_accepted(proc_root, opened, name):
    (add_process(proc_root, 72) / "exe").symlink_to(f"/usr/local/bin/{name}")
    assert interpreter(opened(72)) == f"/usr/local/bin/{name}"


@pytest.mark.parametrize(
    ("target", "message"),
    [
        ("/usr/local/bin/uwsgi", "does not run a python executable"),
        ("/usr/bin/python3 (deleted)", "no longer on disk"),
        ("python3", "no longer on disk"),
    ],
)
def test_anything_else_is_refused_with_the_reason(proc_root, opened, target, message):
    (add_process(proc_root, 73) / "exe").symlink_to(target)
    with pytest.raises(SetupFailed, match=message) as failure:
        interpreter(opened(73))
    assert "uwsgi" not in str(failure.value)  # the target's choice of name stays out


def test_an_unreadable_program_link_is_a_setup_failure(proc_root, opened):
    add_process(proc_root, 74)
    with pytest.raises(SetupFailed, match="could not be read"):
        interpreter(opened(74))


def test_only_the_process_with_the_sessions_start_time_is_opened(proc_root):
    add_process(proc_root, 76, start=5000)
    os.close(open_process(76, 5000, proc=str(proc_root)))
    for pid, start in ((76, 5001), (999, 5000)):
        with pytest.raises(SetupFailed, match=f"process {pid} has exited"):
            open_process(pid, start, proc=str(proc_root))


def launch(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-m", "pyvoyant.peer", *args], capture_output=True, text=True, timeout=30
    )


@pytest.mark.parametrize("args", [[], ["7"], ["x", "1"], ["7", "-1"]])
def test_bad_arguments_end_with_the_setup_code(args):
    done = launch(*args)
    assert done.returncode == SETUP_FAILED
    assert done.stderr.startswith("pyvoyant.peer: usage:")


def test_a_process_that_is_not_the_sessions_one_is_never_entered():
    done = launch(str(os.getpid()), "1", "-c", "pass")  # wrong start time for this pid
    assert done.returncode == SETUP_FAILED
    assert done.stderr == f"pyvoyant.peer: process {os.getpid()} has exited\n"


# The launcher, interrupted once the switch is done: by then a Python signal handler
# could import from the target's files, so the kernel must end it instead.
INTERRUPTED_AFTER_THE_SWITCH = """
import os, signal, time
import pyvoyant.peer as peer
def switched(pid, start, *, reader=False):
    os.kill(os.getpid(), signal.SIGINT)
    time.sleep(5)
    return "/bin/true"
peer.become_peer = switched
peer.main(["1", "1"])
"""


def test_an_interrupt_after_the_switch_is_handled_by_the_kernel_not_by_python():
    # Without coverage: killed by the signal, it would leave a half-written data file.
    environment = {key: value for key, value in os.environ.items() if not key.startswith("COVERAGE")}
    done = subprocess.run(
        [sys.executable, "-I", "-c", INTERRUPTED_AFTER_THE_SWITCH],
        capture_output=True,
        text=True,
        timeout=30,
        env=environment,
    )
    assert done.returncode == -signal.SIGINT
    assert done.stderr == ""


def test_the_effective_capabilities_are_this_process_own():
    with open("/proc/self/status", encoding="ascii") as status:
        shown = next(line for line in status if line.startswith("CapEff:"))
    assert peer.effective_capabilities() == int(shown.split()[1], 16)


def test_yamas_setting_is_read_and_its_absence_is_no_restriction(tmp_path):
    scope = tmp_path / "ptrace_scope"
    scope.write_text("1\n", encoding="ascii")
    assert peer.yama_scope(str(scope)) == 1
    assert peer.yama_scope(str(tmp_path / "missing")) == 0
    scope.write_text("garbled", encoding="ascii")
    assert peer.yama_scope(str(scope)) == 0


def test_the_kernels_last_capability_is_read_or_the_setup_fails_saying_what(tmp_path):
    assert peer._last_capability() >= 37  # CAP_AUDIT_READ, since Linux 3.16
    with pytest.raises(SetupFailed, match=r"highest capability number could not be read from .*missing"):
        peer._last_capability(str(tmp_path / "missing"))
    garbled = tmp_path / "garbled"
    garbled.write_text("not a number", encoding="ascii")
    with pytest.raises(SetupFailed, match="highest capability number"):
        peer._last_capability(str(garbled))


def test_a_process_in_another_user_namespace_is_told_apart(proc_root, opened):
    own = os.open("/proc/self", os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert same_user_namespace(own)
    finally:
        os.close(own)
    base = add_process(proc_root, 77)
    (base / "ns").mkdir()
    (base / "ns" / "user").write_text("", encoding="utf-8")  # any other inode
    assert not same_user_namespace(opened(77))
    with pytest.raises(SetupFailed, match="user namespace"):
        same_user_namespace(opened(7))  # no ns directory at all
