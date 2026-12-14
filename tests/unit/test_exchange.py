"""The directory shared with a target: made, written and read without trusting what is in it.

The directory belongs to the target's user, so these tests plant what that user could:
links, FIFOs, oversized files. A process of this test plays the target.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pyvoyant import exchange as exchange_module
from pyvoyant.errors import ToolFailure
from pyvoyant.exchange import Exchange, Place, target_tmp, unusable
from pyvoyant.procfs import ProcFs

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the exchange works on Linux paths")


@pytest.fixture
def exchange(tmp_path):
    parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    made = Exchange.create(Place(parent, os.getuid(), os.getgid(), (), str(tmp_path)))
    os.close(parent)
    yield made, tmp_path / made.name
    made.close()


def test_a_new_directory_is_owner_only_and_named_as_the_target_sees_it(exchange, tmp_path):
    made, folder = exchange
    assert made.name.startswith("pyvoyant-") and len(made.name) == len("pyvoyant-") + 16
    assert made.target_path == f"{tmp_path}/{made.name}"
    assert folder.stat().st_mode & 0o777 == 0o700


def test_a_write_replaces_a_planted_link_instead_of_following_it(exchange, tmp_path):
    made, folder = exchange
    victim = tmp_path / "victim"
    victim.write_bytes(b"untouched")
    (folder / "agent.json").symlink_to(victim)
    made.write("agent.json", b"{}")
    assert victim.read_bytes() == b"untouched"
    assert not (folder / "agent.json").is_symlink() and (folder / "agent.json").read_bytes() == b"{}"


def test_reads_take_regular_files_of_bounded_size_only(exchange, tmp_path):
    made, folder = exchange
    (tmp_path / "elsewhere").write_bytes(b"secret")
    (folder / "link").symlink_to(tmp_path / "elsewhere")
    os.mkfifo(folder / "fifo")  # nobody writes to it: a blocking open would never return
    (folder / "big").write_bytes(b"x" * 11)
    (folder / "small").write_bytes(b"x" * 10)
    started = time.monotonic()
    assert made.read("link", 100) is None
    assert made.read("fifo", 100) is None
    assert time.monotonic() - started < 1
    assert made.read("big", 10) is None
    assert made.read("small", 10) == b"x" * 10
    assert made.read("missing", 10) is None


def test_removal_tells_who_removed_a_file_and_delete_leaves_nothing(exchange, tmp_path):
    made, folder = exchange
    made.write("req-p1.json", b"{}")
    assert made.exists("req-p1.json") and not made.exists("req-p2.json")
    assert made.remove("req-p1.json")
    assert not made.remove("req-p1.json")  # the agent took it first: the request was taken
    made.write("closed", b"")
    made.delete()
    assert not folder.exists()
    assert made.names() == ([], True)  # the directory is gone, not an error


def test_a_read_only_tmp_is_refused_before_anything_is_made():
    # /sys is read-only in a container that is not privileged, which is how CI runs these.
    if not os.statvfs("/sys").f_flag & os.ST_RDONLY:
        pytest.skip("needs a read-only filesystem: /sys of an unprivileged container")
    place = Place(os.open("/sys", os.O_RDONLY | os.O_DIRECTORY), os.getuid(), os.getgid(), ())
    try:
        assert unusable(place) == (
            "The target's /tmp is on a read-only filesystem, where probes cannot exchange files."
        )
    finally:
        os.close(place.parent)


def test_a_target_of_another_user_needs_the_capabilities_that_hand_the_directory_over(tmp_path, monkeypatch):
    other = os.geteuid() + 1
    os.chmod(tmp_path, 0o1777)  # a /tmp the other user can enter, so that only capabilities are missing
    place = Place(os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY), other, other, (), str(tmp_path))
    try:
        monkeypatch.setattr(exchange_module, "_effective_capabilities", lambda: 1 << 3)  # CAP_FOWNER only
        assert unusable(place) == (
            "The server lacks CAP_CHOWN, CAP_DAC_OVERRIDE: for a target of another user it needs them "
            "to hand the probe's directory in the target's /tmp to that user and still use it."
        )
        monkeypatch.setattr(exchange_module, "_effective_capabilities", lambda: 0b1011)
        assert unusable(place) is None
        # The server's own user: the directory stays its own, no capability is needed.
        monkeypatch.setattr(exchange_module, "_effective_capabilities", lambda: 0)
        same = Place(place.parent, os.geteuid(), os.getegid(), (), str(tmp_path))
        assert unusable(same) is None
    finally:
        os.close(place.parent)


def test_the_effective_capabilities_are_this_process_own():
    status = Path("/proc/self/status").read_text(encoding="ascii")
    shown = next(line for line in status.splitlines() if line.startswith("CapEff:"))
    assert exchange_module._effective_capabilities() == int(shown.split()[1], 16)


def test_a_process_that_has_exited_has_no_place(tmp_path):
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    ticks = ProcFs().start_ticks(child.pid)
    child.wait()
    with pytest.raises(ToolFailure, match=r"could not be prepared: process \d+ has exited\.$"):
        target_tmp(child.pid, ticks)


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root to give a process a root of its own")
def test_a_target_whose_root_has_no_tmp_cannot_hold_probes(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    code = f"import os, sys, time; os.chroot({str(root)!r}); print('in', flush=True); time.sleep(30)"
    child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
    try:
        assert child.stdout.readline() == b"in\n"
        with pytest.raises(ToolFailure, match="The target's /tmp could not be opened: No such file"):
            target_tmp(child.pid, ProcFs().start_ticks(child.pid))
    finally:
        child.kill()
        child.wait()
