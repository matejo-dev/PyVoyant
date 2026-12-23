"""The attach rule and the kill through a process handle, on real processes where it matters.

The rule compares the target with this process: same user, same mount and network
namespace, same root. Processes of another namespace cannot be made here without
privileges the tests do not have, so those branches run against a proc tree on disk
whose entries are links, as the kernel's are.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pyvoyant.debug import access
from pyvoyant.procfs import ProcFs

linux = pytest.mark.skipif(sys.platform != "linux", reason="reads the Linux proc filesystem")


def _fake(tmp_path: Path, *, uid: int, mnt="mnt:[1]", net="net:[2]", root="/") -> Path:
    proc = tmp_path / "proc"
    for name, owner, mount, network, top in (
        ("self", os.geteuid(), "mnt:[1]", "net:[2]", "/"),
        ("42", uid, mnt, net, root),
    ):
        base = proc / name
        (base / "ns").mkdir(parents=True)
        (base / "status").write_text(
            f"Name:\tpython\nUid:\t{owner}\t{owner}\t{owner}\t{owner}\n", encoding="utf-8"
        )
        (base / "ns" / "mnt").symlink_to(mount)
        (base / "ns" / "net").symlink_to(network)
        (base / "root").symlink_to(top)
    return proc


@pytest.fixture(autouse=True)
def no_yama(monkeypatch):
    """The host's Yama setting stays out of the rule's other branches (tested below)."""
    monkeypatch.setattr(access, "yama_scope", lambda: 0)


@linux
def test_a_process_of_this_user_and_namespaces_may_be_attached(tmp_path):
    assert access.attach_refusal(42, _fake(tmp_path, uid=os.geteuid())) is None


@linux
def test_under_yama_only_cap_sys_ptrace_lets_the_debugger_in(tmp_path, monkeypatch):
    proc = _fake(tmp_path, uid=os.geteuid())
    monkeypatch.setattr(access, "effective_capabilities", lambda: 0)
    for scope in (1, 2):
        monkeypatch.setattr(access, "yama_scope", lambda scope=scope: scope)
        assert access.attach_refusal(42, proc) == (
            f"debug_attach is refused: the kernel's Yama module (kernel.yama.ptrace_scope = {scope}) "
            "lets only a holder of CAP_SYS_PTRACE attach to process 42, and this server holds none. "
            "Start the server with CAP_SYS_PTRACE, or use debug_launch."
        )
    monkeypatch.setattr(access, "effective_capabilities", lambda: 1 << 19)
    assert access.attach_refusal(42, proc) is None
    monkeypatch.setattr(access, "yama_scope", lambda: 3)
    assert "lets no process attach to another" in access.attach_refusal(42, proc)


@linux
@pytest.mark.parametrize(
    ("change", "said", "advice"),
    [
        ({"mnt": "mnt:[9]"}, "another mount namespace", "use debug_launch"),
        ({"net": "net:[9]"}, "another network namespace", "use debug_launch"),
        ({"root": "/tmp"}, "another root directory", "shares the server's filesystem view"),
    ],
)
def test_another_namespace_or_root_is_refused(tmp_path, change, said, advice):
    message = access.attach_refusal(42, _fake(tmp_path, uid=os.geteuid(), **change))
    assert message is not None
    assert said in message
    assert advice in message


@linux
def test_what_cannot_be_read_is_refused_not_tried(tmp_path):
    proc = _fake(tmp_path, uid=os.geteuid())
    (proc / "42" / "ns" / "net").unlink()
    message = access.attach_refusal(42, proc)
    assert message and "cannot be checked" in message and "does not try" in message
    (proc / "42" / "status").write_text("Name:\tpython\n", encoding="utf-8")
    assert "cannot be checked (unreadable)" in access.attach_refusal(42, proc)


@linux
def test_a_real_process_of_this_user_passes_and_names_its_interpreter():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert access.attach_refusal(child.pid) is None
        assert access.target_interpreter(child.pid) == os.path.realpath(sys.executable)
    finally:
        child.kill()
        child.wait()


@linux
def test_a_program_that_is_not_python_cannot_drive_the_attach():
    child = subprocess.Popen(["sleep", "60"])
    try:
        with pytest.raises(ValueError, match="does not run a python executable"):
            access.target_interpreter(child.pid)
    finally:
        child.kill()
        child.wait()
    with pytest.raises(ValueError, match="executable cannot be read"):
        access.target_interpreter(child.pid)


@linux
def test_an_interpreter_replaced_on_disk_cannot_drive_the_attach(tmp_path):
    (tmp_path / "7").mkdir()
    (tmp_path / "7" / "exe").symlink_to("/usr/bin/python3.14 (deleted)")  # as the kernel shows it
    with pytest.raises(ValueError, match=r"no longer on disk .* Restart the process"):
        access.target_interpreter(7, tmp_path)


@linux
@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="starts a process as another user")
def test_a_real_process_of_another_user_is_refused_by_its_uid():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], user=1000, group=1000)
    try:
        message = access.attach_refusal(child.pid)
        assert message and "runs as user 1000 and this server as user 0" in message
    finally:
        child.kill()
        child.wait()


@linux
def test_kill_ends_the_process_only_while_it_is_the_same_one():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    ticks = ProcFs().start_ticks(child.pid)
    assert ticks is not None
    assert access.kill(child.pid, ticks + 1) is False  # another start time: another process
    assert child.poll() is None
    assert access.kill(child.pid, ticks) is True
    assert child.wait(timeout=10) == -9
    deadline = time.monotonic() + 10
    while os.path.exists(f"/proc/{child.pid}") and time.monotonic() < deadline:
        time.sleep(0.05)
    assert access.kill(child.pid, ticks) is False  # gone


@linux
def test_kill_of_a_process_whose_entry_vanished_does_nothing(tmp_path):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert access.kill(child.pid, 1, tmp_path) is False  # no stat file to compare with
        assert child.poll() is None
    finally:
        child.kill()
        child.wait()
