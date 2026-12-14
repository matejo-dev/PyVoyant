"""The directory a probe session shares with its target (docs/tool-contract.md, "Files in the target").

It lives in the target's own filesystem, under its /tmp, so that the target reaches it
by a path of its own and nothing is shared with the server's container. It has a random
name per session, is created without following links, and is given to the target's
user with owner-only access. Everything is done through descriptors: the target's /tmp
is opened once, through the descriptor of the session's /proc directory, and every file
is then named relative to the directory's own descriptor.

The directory belongs to the target's user, so anything running as that user can change
what is in it. Files are therefore written without following links (created under a
fresh name, then renamed into place) and read without following links or blocking, as
regular files of bounded size only.

On Windows the server and the target are the same user on the same machine (ADR-0005):
the directory is made in that user's temporary folder, which both reach by the same
path, and it is handled by path (FolderExchange). Probes are offered only when no other
account can reach that folder (unusable), since the directory inherits its access. The
precautions above guard against another user; against the same user they would guard
nothing that user could not do directly.
"""

import contextlib
import os
import secrets
import stat
import sys
import tempfile
from dataclasses import dataclass

from pyvoyant.errors import ToolFailure
from pyvoyant.peer import SetupFailed, credentials, open_process

TARGET_PARENT = "/tmp"
# getattr: these flags do not exist on Windows, where this module is imported too.
_DIRECTORY = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


@dataclass(frozen=True)
class Place:
    """Where a session's directory can be made: the target's /tmp, and who the target is."""

    parent: int  # descriptor of the target's /tmp
    uid: int
    gid: int
    groups: tuple[int, ...]
    path: str = TARGET_PARENT  # the same directory, as the target names it
    where = f"the target's {TARGET_PARENT}"

    def close(self) -> None:
        os.close(self.parent)


@dataclass(frozen=True)
class FolderPlace:
    """Windows: a folder the server and the target, the same user, both reach by ``path``."""

    path: str
    where = "the temporary folder of the target's user"

    def close(self) -> None:
        pass


def target_tmp(pid: int, start_ticks: int) -> "Place | FolderPlace":
    """Where the session's directory goes: on Linux the target's /tmp, opened through its
    /proc directory; on Windows the user's temporary folder. The caller closes it."""
    if sys.platform == "win32":
        from pyvoyant import winapi

        try:
            with winapi.opened(pid, start_ticks):
                pass
        except winapi.Gone:
            raise ToolFailure(
                f"The probe directory could not be prepared: process {pid} has exited."
            ) from None
        return FolderPlace(tempfile.gettempdir())
    try:
        process = open_process(pid, start_ticks)
    except SetupFailed as failure:
        raise ToolFailure(f"The probe directory could not be prepared: {failure}.") from None
    try:
        who = credentials(process)
        root = os.open("root", os.O_RDONLY | os.O_DIRECTORY, dir_fd=process)
        try:
            parent = os.open("tmp", _DIRECTORY, dir_fd=root)
        finally:
            os.close(root)
    except SetupFailed as failure:
        raise ToolFailure(f"The probe directory could not be prepared: {failure}.") from None
    except OSError as error:
        raise ToolFailure(
            f"The target's {TARGET_PARENT} could not be opened: {error.strerror}. Probes need a "
            f"{TARGET_PARENT} directory in the target, and a server allowed to enter its filesystem "
            "(root, plus CAP_SYS_PTRACE when the target runs as another user)."
        ) from None
    finally:
        os.close(process)
    return Place(parent, who.uid, who.gid, who.groups)


# What a directory handed to another user takes, beyond root: CAP_CHOWN to give it to the
# target's user, CAP_FOWNER to make it owner-only once it is no longer the server's, and
# CAP_DAC_OVERRIDE to write requests and read captures in it then. With any one of them
# dropped from the server's container, probes failed (measured once). Docker's default
# set holds all three; a container that drops every capability has none of them.
_OWNERSHIP = (("CAP_CHOWN", 0), ("CAP_DAC_OVERRIDE", 1), ("CAP_FOWNER", 3))


def _effective_capabilities() -> int:
    with open("/proc/self/status", encoding="ascii") as status:
        shown = next(line for line in status if line.startswith("CapEff:"))
    return int(shown.split()[1], 16)


def unusable(place: "Place | FolderPlace") -> str | None:
    """Why a directory made in ``place`` would not work, when that can be told without making one."""
    if isinstance(place, FolderPlace):
        if not os.path.isdir(place.path) or not os.access(place.path, os.W_OK | os.X_OK):
            return f"The temporary folder {place.path} cannot be written to, so probes cannot exchange files."
        return _shared(place.path) if sys.platform == "win32" else None
    found = os.fstat(place.parent)
    if os.fstatvfs(place.parent).f_flag & os.ST_RDONLY:
        return (
            f"The target's {TARGET_PARENT} is on a read-only filesystem, where probes cannot exchange files."
        )
    if found.st_uid == place.uid:
        search = found.st_mode & stat.S_IXUSR
    elif found.st_gid == place.gid or found.st_gid in place.groups:
        search = found.st_mode & stat.S_IXGRP
    else:
        search = found.st_mode & stat.S_IXOTH
    if not search:
        return f"The target's user cannot enter its own {TARGET_PARENT}, where probes exchange files."
    # NOTE: a target of the server's own user but another group still needs CAP_CHOWN for
    # the group change, unless the server is in that group; that case is not checked here.
    if place.uid != os.geteuid():
        effective = _effective_capabilities()
        missing = [name for name, bit in _OWNERSHIP if not effective >> bit & 1]
        if missing:
            return (
                f"The server lacks {', '.join(missing)}: for a target of another user it needs them to "
                f"hand the probe's directory in the target's {TARGET_PARENT} to that user and still use it."
            )
    return None


def _shared(path: str) -> str | None:
    """Why probes are not offered in a Windows folder that other accounts can reach: the
    session's directory inherits the folder's access, and what it holds is the values
    probes capture and code the target runs."""
    from pyvoyant import winapi

    others = winapi.others_with_access(path)
    if others is None:
        return (
            f"Who can open the temporary folder {path} cannot be read, so whether others could "
            "read the probes' captures or change the code the target runs from it cannot be told."
        )
    if others:
        return (
            f"The temporary folder {path} is open to {', '.join(others)}, who could read the probes' "
            "captures or change the code the target runs from it. Start the server with TMP set to "
            "a folder only its user, SYSTEM and the Administrators can open."
        )
    return None


def create(place: "Place | FolderPlace") -> "Exchange | FolderExchange":
    """A new directory for one session, in ``place``."""
    if isinstance(place, FolderPlace):
        return FolderExchange.create(place)
    return Exchange.create(place)


class Exchange:
    where = f"the target's {TARGET_PARENT}"

    def __init__(self, descriptor: int, parent: int, name: str, target_path: str):
        self._fd = descriptor
        self._parent = parent
        self.name = name
        self.target_path = target_path

    @classmethod
    def create(cls, place: Place) -> "Exchange":
        """A new directory in ``place``, owned by the target's user, owner-only."""
        name = "pyvoyant-" + secrets.token_hex(8)
        os.mkdir(name, 0o700, dir_fd=place.parent)
        descriptor = os.open(name, _DIRECTORY, dir_fd=place.parent)
        try:
            found = os.fstat(descriptor)
            # Made just now by this process: anything else was swapped in by someone else.
            if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.geteuid():
                raise ToolFailure(
                    "The probe directory was replaced while it was being made; nothing was sent."
                )
            os.fchown(descriptor, place.uid, place.gid)
            os.fchmod(descriptor, 0o700)
        except BaseException:
            os.close(descriptor)
            raise
        return cls(descriptor, os.dup(place.parent), name, f"{place.path}/{name}")

    def write(self, name: str, data: bytes) -> None:
        """Puts ``data`` under ``name`` in one step, never through a link."""
        temporary = f".s-{secrets.token_hex(6)}"
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=self._fd
        )
        try:
            os.write(descriptor, data)
        finally:
            os.close(descriptor)
        os.rename(temporary, name, src_dir_fd=self._fd, dst_dir_fd=self._fd)

    def read(self, name: str, limit: int) -> bytes | None:
        """The content of a regular file of at most ``limit`` bytes, or None."""
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self._fd)
        except OSError:
            return None
        try:
            found = os.fstat(descriptor)
            if not stat.S_ISREG(found.st_mode) or found.st_size > limit:
                return None
            data = bytearray()
            while len(data) <= limit and (chunk := os.read(descriptor, 65536)):
                data += chunk
            return bytes(data) if len(data) <= limit else None
        finally:
            os.close(descriptor)

    def names(self, limit: int | None = None) -> tuple[list[str], bool]:
        """At most ``limit`` names in the directory, and whether that was all of them."""
        found: list[str] = []
        try:
            with os.scandir(self._fd) as entries:
                for entry in entries:
                    if limit is not None and len(found) == limit:
                        return found, False
                    found.append(entry.name)
        except OSError:
            return found, False
        return found, True

    def exists(self, name: str) -> bool:
        """Whether ``name`` is a regular file (a link or a directory is not)."""
        try:
            found = os.stat(name, dir_fd=self._fd, follow_symlinks=False)
        except OSError:
            return False
        return stat.S_ISREG(found.st_mode)

    def remove(self, name: str) -> bool:
        """True if this call removed the file; False if it was not there or could not be
        removed (a directory put in its place, for instance)."""
        try:
            os.unlink(name, dir_fd=self._fd)
        except OSError:
            return False
        return True

    def gone(self) -> bool:
        """Whether the directory is no longer the one the target reaches by its path:
        deleted, renamed or replaced."""
        try:
            here = os.fstat(self._fd)
            there = os.stat(self.name, dir_fd=self._parent, follow_symlinks=False)
        except OSError:
            return True
        return (here.st_dev, here.st_ino) != (there.st_dev, there.st_ino)

    def delete(self) -> None:
        """Removes every file, then the directory. Best-effort: the target may hold it."""
        for name in self.names()[0]:
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=self._fd)
        with contextlib.suppress(OSError):
            os.rmdir(self.name, dir_fd=self._parent)

    def close(self) -> None:
        for descriptor in (self._fd, self._parent):
            with contextlib.suppress(OSError):
                os.close(descriptor)


class FolderExchange:
    """The session's directory handled by path: Windows, where the server and the target are
    the same user (see the module's docstring). The same operations as Exchange."""

    where = FolderPlace.where

    def __init__(self, path: str, identity: tuple[int, int]):
        self._path = path
        self._identity = identity
        self.name = os.path.basename(path)
        self.target_path = path

    @classmethod
    def create(cls, place: FolderPlace) -> "FolderExchange":
        """A new directory in ``place``. It inherits the folder's access, which ``unusable``
        found to be its user's only."""
        path = os.path.join(place.path, "pyvoyant-" + secrets.token_hex(8))
        os.mkdir(path)
        found = os.stat(path, follow_symlinks=False)
        return cls(path, (found.st_dev, found.st_ino))

    def _file(self, name: str) -> str:
        return os.path.join(self._path, name)

    def write(self, name: str, data: bytes) -> None:
        """Puts ``data`` under ``name`` in one step."""
        temporary = self._file(f".s-{secrets.token_hex(6)}")
        with open(temporary, "xb") as file:
            file.write(data)
        os.replace(temporary, self._file(name))

    def read(self, name: str, limit: int) -> bytes | None:
        """The content of a regular file of at most ``limit`` bytes, or None."""
        try:
            found = os.stat(self._file(name), follow_symlinks=False)
            if not stat.S_ISREG(found.st_mode) or found.st_size > limit:
                return None
            with open(self._file(name), "rb") as file:
                data = file.read(limit + 1)
        except OSError:
            return None
        return data if len(data) <= limit else None

    def names(self, limit: int | None = None) -> tuple[list[str], bool]:
        """At most ``limit`` names in the directory, and whether that was all of them."""
        found: list[str] = []
        try:
            with os.scandir(self._path) as entries:
                for entry in entries:
                    if limit is not None and len(found) == limit:
                        return found, False
                    found.append(entry.name)
        except OSError:
            return found, False
        return found, True

    def exists(self, name: str) -> bool:
        """Whether ``name`` is a regular file (a link or a directory is not)."""
        try:
            return stat.S_ISREG(os.stat(self._file(name), follow_symlinks=False).st_mode)
        except OSError:
            return False

    def remove(self, name: str) -> bool:
        """True if this call removed the file; False if it was not there or could not be removed."""
        try:
            os.unlink(self._file(name))
        except OSError:
            return False
        return True

    def gone(self) -> bool:
        """Whether the directory is no longer the one made for the session."""
        try:
            found = os.stat(self._path, follow_symlinks=False)
        except OSError:
            return True
        return not stat.S_ISDIR(found.st_mode) or (found.st_dev, found.st_ino) != self._identity

    def delete(self) -> None:
        """Removes every file, then the directory. Best-effort: the target may hold it."""
        if self.gone():
            return  # not ours any more: nothing in it is removed
        for name in self.names()[0]:
            with contextlib.suppress(OSError):
                os.unlink(self._file(name))
        with contextlib.suppress(OSError):
            os.rmdir(self._path)

    def close(self) -> None:
        pass
