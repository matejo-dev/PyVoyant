import os

import pytest

from pyvoyant.procfs import COMMAND_LINE_LIMIT, ProcFs

from .conftest import add_process


def test_only_numeric_entries_are_processes(procfs):
    assert procfs.pids() == [7, 8]


def test_a_missing_proc_root_lists_nothing(tmp_path):
    assert ProcFs(tmp_path / "absent").pids() == []


def test_a_process_is_described_from_its_files(procfs):
    process = procfs.read(7)
    assert (process.pid, process.parent_pid, process.name, process.user) == (7, 1, "python", "app")
    assert process.start_ticks == 5000
    assert process.is_python
    assert process.command_line == "python hang.py"


def test_python_is_recognised_by_what_is_mapped_not_by_the_name(proc_root, procfs):
    add_process(
        proc_root,
        20,
        name="gunicorn: worker",
        maps="7f00-7f01 r-xp 0 08:01 9 /usr/lib/libpython3.11.so.1.0\n",
    )
    add_process(proc_root, 21, name="python-ish", maps="7f00-7f01 r-xp 0 08:01 9 /opt/pythonista/bin/tool\n")
    add_process(
        proc_root, 22, name="py", maps="7f00-7f01 rw-p 0 00:00 0\n7f02-7f03 r-xp 0 08:01 9 /usr/bin/python3\n"
    )
    assert procfs.read(20).is_python
    assert procfs.read(21).is_python is False
    assert procfs.read(22).is_python
    assert procfs.read(8).is_python is False


@pytest.mark.parametrize("file", ["/usr/bin/python3.14", "/usr/lib/libpython3.14.so.1.0"])
def test_python_is_recognised_after_an_upgrade_replaced_its_files(proc_root, procfs, file):
    add_process(proc_root, 23, name="app", maps=f"7f00-7f01 r-xp 0 08:01 9 {file} (deleted)\n")
    assert procfs.read(23).is_python


def test_the_start_time_is_found_after_a_name_with_spaces_and_parentheses(proc_root, procfs):
    add_process(proc_root, 30, name="a) (b c", start=777)
    assert procfs.start_ticks(30) == 777
    assert procfs.read(30).name == "a) (b c"


def test_a_process_that_is_gone_or_half_gone_reads_as_absent(proc_root, procfs):
    assert procfs.start_ticks(999) is None
    assert procfs.read(999) is None
    (add_process(proc_root, 31) / "status").unlink()
    assert procfs.read(31) is None
    (add_process(proc_root, 32) / "status").write_text("Name:\tx\n", encoding="utf-8")
    assert procfs.read(32) is None
    (add_process(proc_root, 33) / "stat").write_text("33 (x) S 1\n", encoding="utf-8")
    assert procfs.read(33) is None


def test_unreadable_maps_and_command_line_are_not_fatal(proc_root, procfs):
    base = add_process(proc_root, 40)
    (base / "maps").unlink()
    (base / "cmdline").unlink()
    process = procfs.read(40)
    assert process.is_python is None  # unknown, which is not the same as "no"
    assert process.command_line is None


def test_a_kernel_thread_has_no_command_line_and_a_long_one_is_cut(proc_root, procfs):
    add_process(proc_root, 41, cmdline=b"")
    add_process(proc_root, 42, cmdline=b"x" * (COMMAND_LINE_LIMIT + 5))
    assert procfs.read(41).command_line is None
    assert procfs.read(42).command_line == "x" * COMMAND_LINE_LIMIT + "..."


def test_the_user_falls_back_to_the_number(proc_root, procfs):
    add_process(proc_root, 50, uid=4242)  # not in the target's user database
    add_process(proc_root, 51, passwd=None)  # no database readable
    add_process(proc_root, 52, uid=1000, passwd="evil\x1b[31m name:x:1000:1000::/:/bin/sh\n")
    assert procfs.read(50).user == "4242"
    assert procfs.read(51).user == "1000"
    assert procfs.read(52).user == "1000"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX special files")
def test_a_user_database_that_is_a_link_or_a_pipe_is_not_read(proc_root, procfs, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("planted:x:1000:1000::/:/bin/sh\n", encoding="utf-8")
    linked = add_process(proc_root, 60, passwd=None) / "root" / "etc"
    linked.mkdir(parents=True)
    (linked / "passwd").symlink_to(outside)
    piped = add_process(proc_root, 61, passwd=None) / "root" / "etc"
    piped.mkdir(parents=True)
    os.mkfifo(piped / "passwd")
    assert procfs.read(60).user == "1000"
    assert procfs.read(61).user == "1000"  # and does not wait for a writer
