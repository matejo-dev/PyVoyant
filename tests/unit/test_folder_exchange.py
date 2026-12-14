"""The probe directory handled by path, as on Windows (exchange.FolderExchange).

It runs on every platform: nothing in it depends on Windows but the choice to use it,
which test_probes.py covers. The guarantees are those of the descriptor-based Exchange
that matter between processes of one user: writes land in one step, reads are bounded,
and a directory that is no longer the session's own is left alone.
"""

import os
import shutil
import subprocess
import sys

import pytest

from pyvoyant.exchange import FolderExchange, FolderPlace, create, unusable

from .conftest import private

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="the access list of a Windows folder")


@pytest.fixture
def exchange(tmp_path):
    made = create(FolderPlace(str(tmp_path)))
    yield made, tmp_path / made.name
    made.close()


def test_a_new_directory_is_named_as_the_target_sees_it(exchange, tmp_path):
    made, folder = exchange
    assert isinstance(made, FolderExchange)
    assert made.name.startswith("pyvoyant-") and len(made.name) == len("pyvoyant-") + 16
    assert made.target_path == os.path.join(str(tmp_path), made.name)
    assert folder.is_dir() and not made.gone()
    assert made.where == FolderPlace.where


def test_a_write_replaces_what_was_there_and_leaves_no_temporary_file(exchange):
    made, folder = exchange
    made.write("agent.json", b"old")
    made.write("agent.json", b"new")
    assert (folder / "agent.json").read_bytes() == b"new"
    assert made.names() == (["agent.json"], True)


def test_reads_take_regular_files_of_bounded_size_only(exchange):
    made, folder = exchange
    (folder / "big").write_bytes(b"x" * 11)
    (folder / "small").write_bytes(b"x" * 10)
    (folder / "sub").mkdir()
    assert made.read("big", 10) is None
    assert made.read("small", 10) == b"x" * 10
    assert made.read("sub", 10) is None
    assert made.read("missing", 10) is None
    assert made.exists("small") and not made.exists("sub") and not made.exists("missing")


def test_a_file_that_grows_between_the_check_and_the_read_is_refused(exchange, monkeypatch):
    made, folder = exchange
    (folder / "status").write_bytes(b"x" * 4)
    real_open = open

    def grown(path, *args, **kwargs):
        with real_open(path, "ab") as file:  # the writer appends after the size was checked
            file.write(b"y" * 10)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", grown)
    assert made.read("status", 10) is None


def test_names_stop_at_the_limit_and_say_so(exchange):
    made, folder = exchange
    for index in range(3):
        (folder / f"cap-{index}").write_bytes(b"")
    names, complete = made.names(2)
    assert len(names) == 2 and not complete
    assert sorted(made.names(3)[0]) == ["cap-0", "cap-1", "cap-2"]


def test_removal_tells_who_removed_a_file_and_delete_leaves_nothing(exchange):
    made, folder = exchange
    made.write("req-p1.json", b"{}")
    assert made.remove("req-p1.json")
    assert not made.remove("req-p1.json")  # the agent took it first: the request was taken
    made.write("closed", b"")
    made.delete()
    assert not folder.exists()
    assert made.gone()
    assert made.names() == ([], False)  # the directory is gone: nothing can be listed


def test_a_directory_put_in_place_of_the_sessions_is_not_emptied(exchange, tmp_path):
    made, folder = exchange
    # Moved aside, not deleted: a deleted directory's inode number can be given at once to
    # the next one made (Linux), which would then look like the same directory.
    folder.rename(tmp_path / "moved")
    folder.mkdir()  # same path, another directory: not the session's any more
    (folder / "keep").write_bytes(b"someone else's")
    assert made.gone()
    made.delete()
    assert (folder / "keep").read_bytes() == b"someone else's"


def test_a_file_put_in_place_of_the_directory_is_gone(exchange):
    made, folder = exchange
    shutil.rmtree(folder)
    folder.write_bytes(b"")
    assert made.gone()


def test_a_folder_that_does_not_exist_cannot_hold_probes(tmp_path):
    missing = str(tmp_path / "missing")
    assert unusable(FolderPlace(missing)) == (
        f"The temporary folder {missing} cannot be written to, so probes cannot exchange files."
    )
    assert unusable(FolderPlace(str(private(tmp_path)))) is None


@windows_only
@pytest.mark.parametrize("passed_on_only", [False, True])
def test_a_folder_another_account_can_reach_holds_no_probes(tmp_path, passed_on_only):
    from pyvoyant import winapi

    folder = private(tmp_path)
    assert winapi.others_with_access(str(folder)) == []
    # Authenticated Users may read; an entry passed on only to what is made in the folder
    # counts as much, since the session's directory is made there.
    grant = "*S-1-5-11:(OI)(CI)(IO)R" if passed_on_only else "*S-1-5-11:(OI)(CI)R"
    subprocess.run(["icacls", str(folder), "/grant", grant], capture_output=True, check=True)
    (named,) = winapi.others_with_access(str(folder))
    assert unusable(FolderPlace(str(folder))) == (
        f"The temporary folder {folder} is open to {named}, who could read the probes' captures or "
        "change the code the target runs from it. Start the server with TMP set to a folder only "
        "its user, SYSTEM and the Administrators can open."
    )
