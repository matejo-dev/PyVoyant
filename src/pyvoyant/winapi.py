"""Windows: what the server needs from the operating system, through the Win32 API (ADR-0005).

Imported only on Windows (see pyvoyant.host). The server and its targets are the same
user on the same machine, so nothing here crosses a user boundary: a process of another
user, or an elevated one when the server is not, is refused or shown as unknown, never
worked around.

A process is named by its id and its creation time, as on Linux by its id and start
time. While the server holds a handle to a process, Windows does not reuse its id, so a
check made through a handle stays true for as long as the handle is open.
"""

import asyncio
import contextlib
import ctypes
import datetime
import os
import re
from collections.abc import Iterator
from ctypes import wintypes
from typing import Any

from pyvoyant.procfs import COMMAND_LINE_LIMIT, ProcessInfo, iso

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")

HANDLE = wintypes.HANDLE
DWORD = wintypes.DWORD
BOOL = wintypes.BOOL
PDWORD = ctypes.POINTER(DWORD)

PROCESS_TERMINATE = 0x0001
PROCESS_CREATE_THREAD = 0x0002
PROCESS_VM_OPERATION = 0x0008
PROCESS_VM_READ = 0x0010
PROCESS_VM_WRITE = 0x0020
PROCESS_SET_QUOTA = 0x0100
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_SUSPEND_RESUME = 0x0800
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
TOKEN_QUERY = 0x0008
TOKEN_USER = 1
WAIT_TIMEOUT = 0x102
CREATE_SUSPENDED = 0x00000004
LIST_MODULES_ALL = 0x03
PROCESS_BASIC_INFORMATION_CLASS = 0
PROCESS_COMMAND_LINE_INFORMATION = 60
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x0008
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
SE_FILE_OBJECT = 1
OWNER_SECURITY_INFORMATION = 0x1
DACL_SECURITY_INFORMATION = 0x4
# 1970-01-01 in FILETIME, which counts 100-ns units since 1601-01-01.
_EPOCH_AS_FILETIME = 116444736000000000
# An interpreter, not a launcher: a venv's python.exe loads no python DLL
# (tests/unit/test_winapi.py). python3.dll alone is the stable-ABI forwarder.
_PYTHON_DLL = re.compile(r"python\d{2,}t?(_d)?\.dll", re.IGNORECASE)
_PYTHON_EXE = re.compile(r"pythonw?[\d.]*t?(_d)?\.exe", re.IGNORECASE)


class FILETIME(ctypes.Structure):
    _fields_ = [("low", DWORD), ("high", DWORD)]


class PROCESS_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("ExitStatus", ctypes.c_long),
        ("PebBaseAddress", ctypes.c_void_p),
        ("AffinityMask", ctypes.c_size_t),
        ("BasePriority", ctypes.c_long),
        ("UniqueProcessId", ctypes.c_size_t),
        ("InheritedFromUniqueProcessId", ctypes.c_size_t),
    ]


class UNICODE_STRING(ctypes.Structure):
    _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_ulonglong) for name in ("reads", "writes", "others", "read", "written", "other")
    ]


class ACL(ctypes.Structure):
    _fields_ = [
        ("AclRevision", ctypes.c_ubyte),
        ("Sbz1", ctypes.c_ubyte),
        ("AclSize", wintypes.WORD),
        ("AceCount", wintypes.WORD),
        ("Sbz2", wintypes.WORD),
    ]


class ACE_HEADER(ctypes.Structure):
    _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", wintypes.WORD)]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", DWORD),
        ("SchedulingClass", DWORD),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _declare(function: Any, restype: Any, *argtypes: Any) -> None:
    function.restype = restype
    function.argtypes = argtypes


_declare(kernel32.OpenProcess, HANDLE, DWORD, BOOL, DWORD)
_declare(kernel32.CloseHandle, BOOL, HANDLE)
_declare(kernel32.GetCurrentProcess, HANDLE)
_declare(kernel32.GetProcessTimes, BOOL, HANDLE, *[ctypes.POINTER(FILETIME)] * 4)
_declare(kernel32.WaitForSingleObject, DWORD, HANDLE, DWORD)
_declare(kernel32.QueryFullProcessImageNameW, BOOL, HANDLE, DWORD, wintypes.LPWSTR, PDWORD)
_declare(kernel32.K32EnumProcesses, BOOL, PDWORD, DWORD, PDWORD)
_declare(
    kernel32.K32EnumProcessModulesEx, BOOL, HANDLE, ctypes.POINTER(wintypes.HMODULE), DWORD, PDWORD, DWORD
)
_declare(kernel32.K32GetModuleBaseNameW, DWORD, HANDLE, wintypes.HMODULE, wintypes.LPWSTR, DWORD)
_declare(kernel32.TerminateProcess, BOOL, HANDLE, wintypes.UINT)
_declare(kernel32.CreateJobObjectW, HANDLE, ctypes.c_void_p, wintypes.LPCWSTR)
_declare(kernel32.SetInformationJobObject, BOOL, HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD)
_declare(kernel32.AssignProcessToJobObject, BOOL, HANDLE, HANDLE)
_declare(kernel32.TerminateJobObject, BOOL, HANDLE, wintypes.UINT)
_declare(kernel32.LocalFree, ctypes.c_void_p, ctypes.c_void_p)
_declare(advapi32.OpenProcessToken, BOOL, HANDLE, DWORD, ctypes.POINTER(HANDLE))
_declare(advapi32.GetTokenInformation, BOOL, HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD, PDWORD)
_declare(advapi32.EqualSid, BOOL, ctypes.c_void_p, ctypes.c_void_p)
_declare(advapi32.ConvertSidToStringSidW, BOOL, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
_declare(
    advapi32.GetNamedSecurityInfoW,
    DWORD,
    wintypes.LPCWSTR,
    ctypes.c_int,
    DWORD,
    *[ctypes.POINTER(ctypes.c_void_p)] * 5,
)
_declare(advapi32.GetAce, BOOL, ctypes.c_void_p, DWORD, ctypes.POINTER(ctypes.c_void_p))
_declare(
    advapi32.LookupAccountSidW,
    BOOL,
    wintypes.LPCWSTR,
    ctypes.c_void_p,
    wintypes.LPWSTR,
    PDWORD,
    wintypes.LPWSTR,
    PDWORD,
    PDWORD,
)
_declare(
    ntdll.NtQueryInformationProcess,
    ctypes.c_long,
    HANDLE,
    ctypes.c_ulong,
    ctypes.c_void_p,
    ctypes.c_ulong,
    ctypes.POINTER(ctypes.c_ulong),
)
_declare(ntdll.NtResumeProcess, ctypes.c_long, HANDLE)


class Gone(Exception):
    """The process has exited, or its id now names another process."""


def _error(step: str) -> OSError:
    code = ctypes.get_last_error()
    return OSError(0, f"{step} failed: {ctypes.FormatError(code).strip()}", None, code)


def open_handle(pid: int, access: int) -> int | None:
    """A handle with ``access`` to ``pid``, or None when the process is gone or refuses it."""
    handle = kernel32.OpenProcess(access, False, pid)
    return handle or None


def close(handle: int) -> None:
    kernel32.CloseHandle(handle)


def running(handle: int) -> bool:
    """Whether the process has not exited. A handle keeps an exited process's object, and its
    creation time, readable: an open handle alone does not mean the process runs."""
    return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT


def creation_ticks(handle: int) -> int | None:
    """When the process was created, in 100-ns units since 1601 (FILETIME)."""
    created, exited, kernel, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
    times = (ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user))
    if not kernel32.GetProcessTimes(handle, *times):
        return None
    return created.high << 32 | created.low


@contextlib.contextmanager
def opened(pid: int, start_ticks: int, access: int = 0) -> Iterator[int]:
    """A handle to the session's process, checked to be it. Raises Gone otherwise.

    While the handle is open the id cannot be given to another process, so whatever is
    done through it, or with the id, reaches this process."""
    handle = open_handle(pid, access | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE)
    if handle is None:
        raise Gone
    try:
        if not running(handle) or creation_ticks(handle) != start_ticks:
            raise Gone
        yield handle
    finally:
        close(handle)


def image_path(handle: int) -> str | None:
    size = DWORD(32768)
    buffer = ctypes.create_unicode_buffer(size.value)
    if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
        return None
    return buffer.value


def is_interpreter_program(path: str) -> bool:
    """Whether a program can be run on its own as a Python interpreter (python.exe, pythonw.exe)."""
    return bool(_PYTHON_EXE.fullmatch(os.path.basename(path)))


def parent_pid(handle: int) -> int | None:
    info = PROCESS_BASIC_INFORMATION()
    status = ntdll.NtQueryInformationProcess(
        handle, PROCESS_BASIC_INFORMATION_CLASS, ctypes.byref(info), ctypes.sizeof(info), None
    )
    return int(info.InheritedFromUniqueProcessId) if status >= 0 else None


def command_line(handle: int) -> str | None:
    """The process's command line, as it was given to it (one string on Windows)."""
    size = ctypes.c_ulong(0)
    ntdll.NtQueryInformationProcess(handle, PROCESS_COMMAND_LINE_INFORMATION, None, 0, ctypes.byref(size))
    if not size.value or size.value > 1024 * 1024:
        return None
    buffer = ctypes.create_string_buffer(size.value)
    status = ntdll.NtQueryInformationProcess(
        handle, PROCESS_COMMAND_LINE_INFORMATION, buffer, size.value, ctypes.byref(size)
    )
    if status < 0:
        return None
    text = UNICODE_STRING.from_buffer(buffer)
    return ctypes.wstring_at(text.Buffer, text.Length // 2) if text.Buffer else ""


def module_names(handle: int) -> list[str] | None:
    """The base names of the modules the process has loaded; None when it may not be read."""
    count = 1024
    while True:
        modules = (wintypes.HMODULE * count)()
        needed = DWORD()
        if not kernel32.K32EnumProcessModulesEx(
            handle, modules, ctypes.sizeof(modules), ctypes.byref(needed), LIST_MODULES_ALL
        ):
            return None
        found = needed.value // ctypes.sizeof(wintypes.HMODULE)
        if found <= count:
            break
        count = found
    names = []
    buffer = ctypes.create_unicode_buffer(260)
    for module in modules[:found]:
        if kernel32.K32GetModuleBaseNameW(handle, module, buffer, 260):
            names.append(buffer.value)
    return names


def _token_user(handle: int) -> ctypes.Array[ctypes.c_char] | None:
    """The TOKEN_USER of the process, whose first field points at its user's SID."""
    token = HANDLE()
    if not advapi32.OpenProcessToken(handle, TOKEN_QUERY, ctypes.byref(token)):
        return None
    try:
        needed = DWORD()
        advapi32.GetTokenInformation(token, TOKEN_USER, None, 0, ctypes.byref(needed))
        if not needed.value:
            return None
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, TOKEN_USER, buffer, needed.value, ctypes.byref(needed)):
            return None
        return buffer
    finally:
        close(token.value)


def _sid(token_user: ctypes.Array[ctypes.c_char]) -> int:
    return ctypes.c_void_p.from_buffer(token_user).value or 0


_OWN_USER = None


def _own_user() -> ctypes.Array[ctypes.c_char] | None:
    global _OWN_USER
    if _OWN_USER is None:
        _OWN_USER = _token_user(kernel32.GetCurrentProcess())
    return _OWN_USER


def same_user(handle: int) -> bool | None:
    """Whether the process runs as this server's user; None when that cannot be read."""
    theirs, ours = _token_user(handle), _own_user()
    if theirs is None or ours is None:
        return None
    return bool(advapi32.EqualSid(_sid(theirs), _sid(ours)))


def user_name(handle: int) -> str:
    """DOMAIN\\name of the process's user, its SID when the name cannot be found, or "unknown"."""
    found = _token_user(handle)
    if found is None:
        return "unknown"
    return _account(_sid(found))


def _account(sid: int) -> str:
    """DOMAIN\\name of the account, its SID when the name cannot be found, or "unknown"."""
    name, domain = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256)
    name_size, domain_size, use = DWORD(256), DWORD(256), DWORD()
    if advapi32.LookupAccountSidW(
        None, sid, name, ctypes.byref(name_size), domain, ctypes.byref(domain_size), ctypes.byref(use)
    ):
        return f"{domain.value}\\{name.value}" if domain.value else name.value
    return _sid_text(sid) or "unknown"


def _sid_text(sid: int) -> str | None:
    """The SID as S-1-..., or None."""
    text = ctypes.c_void_p()
    if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        return None
    try:
        return ctypes.wstring_at(text.value)
    finally:
        kernel32.LocalFree(text.value)


# Accounts that may reach the user's own folders: SYSTEM and the Administrators can take any
# file anyway; CREATOR OWNER stands for whoever makes something in the folder, the server's
# user for what it makes; OWNER RIGHTS for the folder's owner, which is checked on its own
# (os.mkdir with mode 0o700 grants these last three, CPython 3.13+).
_TRUSTED = {"S-1-5-18", "S-1-5-32-544", "S-1-3-0", "S-1-3-4"}
# Entries that grant access, by type. The plain and the callback forms hold the account
# right after the access mask; the others (compound, object) never appear on files and
# are counted as granting to someone unknown. The denying types only take access away.
_GRANTS_TO_SID = (0, 9)
_GRANTS_OTHER = (4, 5, 11)


def others_with_access(path: str) -> list[str] | None:
    """Who, besides this server's user, SYSTEM and the Administrators, can reach the folder
    at ``path`` or what is made in it: its owner when another, then each account an entry of
    its access list grants anything to, entries that only pass on to what is made in it
    included. "Everyone" when it has no access list at all. None when that cannot be read."""
    ours = _own_user()
    if ours is None:
        return None
    owner, dacl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    failed = advapi32.GetNamedSecurityInfoW(
        path,
        SE_FILE_OBJECT,
        OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
        ctypes.byref(owner),
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(descriptor),
    )
    if failed:
        return None
    try:

        def trusted(sid: int) -> bool:
            return bool(advapi32.EqualSid(sid, _sid(ours))) or _sid_text(sid) in _TRUSTED

        others = [] if trusted(owner.value) else [_account(owner.value)]
        if not dacl.value:
            return [*others, "Everyone"]
        for index in range(ACL.from_address(dacl.value).AceCount):
            entry = ctypes.c_void_p()
            if not advapi32.GetAce(dacl.value, index, ctypes.byref(entry)):
                return None
            kind = ACE_HEADER.from_address(entry.value).AceType
            if kind in _GRANTS_TO_SID:
                sid = entry.value + ctypes.sizeof(ACE_HEADER) + ctypes.sizeof(DWORD)
                if not trusted(sid):
                    others.append(_account(sid))
            elif kind in _GRANTS_OTHER:
                others.append(f"an entry of type {kind}")
        return list(dict.fromkeys(others))
    finally:
        kernel32.LocalFree(descriptor.value)


class Processes:
    """The processes of this machine, with the same answers as pyvoyant.procfs.ProcFs."""

    def pids(self) -> list[int]:
        count = 4096
        while True:
            found = (DWORD * count)()
            used = DWORD()
            if not kernel32.K32EnumProcesses(found, ctypes.sizeof(found), ctypes.byref(used)):
                return []
            listed = used.value // ctypes.sizeof(DWORD)
            if listed < count:
                return sorted(pid for pid in found[:listed] if pid)
            count *= 2

    @staticmethod
    def started_at(start_ticks: int) -> str | None:
        """The wall-clock time of a creation time given as a FILETIME."""
        seconds = (start_ticks - _EPOCH_AS_FILETIME) / 10_000_000
        return iso(datetime.datetime.fromtimestamp(seconds, datetime.UTC))

    def start_ticks(self, pid: int) -> int | None:
        """When the process was created; None if it is gone. With the pid it names a process."""
        handle = open_handle(pid, PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE)
        if handle is None:
            return None
        try:
            return creation_ticks(handle) if running(handle) else None
        finally:
            close(handle)

    def read(self, pid: int) -> ProcessInfo | None:
        handle = open_handle(pid, PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE)
        if handle is None:
            return None  # gone, or a protected process this server may not even name
        try:
            start = creation_ticks(handle)
            if start is None or not running(handle):
                return None
            program = image_path(handle)
            line = command_line(handle)
            if line is not None and len(line) > COMMAND_LINE_LIMIT:
                line = line[:COMMAND_LINE_LIMIT] + "..."
            return ProcessInfo(
                pid=pid,
                parent_pid=parent_pid(handle) or 0,
                name=os.path.basename(program) if program else "unknown",
                user=user_name(handle),
                start_ticks=start,
                is_python=self._is_python(pid),
                command_line=line or None,
            )
        finally:
            close(handle)

    @staticmethod
    def _is_python(pid: int) -> bool | None:
        """Whether the process has an interpreter DLL loaded. Unknown (None) when this server
        may not read its modules: another user's process, or an elevated one."""
        handle = open_handle(pid, PROCESS_QUERY_INFORMATION | PROCESS_VM_READ)
        if handle is None:
            return None
        try:
            names = module_names(handle)
        finally:
            close(handle)
        if names is None:
            return None
        return any(_PYTHON_DLL.fullmatch(name) for name in names)


# --- the attach rule and ending a process ----------------------------------------------------

# What debugpy needs to load its debugger into a running process.
INJECT_ACCESS = (
    PROCESS_CREATE_THREAD
    | PROCESS_VM_OPERATION
    | PROCESS_VM_READ
    | PROCESS_VM_WRITE
    | PROCESS_QUERY_INFORMATION
)


def attach_refusal(pid: int) -> str | None:
    """Why the debugger must not be attached to ``pid``, or None when it may be."""
    handle = open_handle(pid, PROCESS_QUERY_LIMITED_INFORMATION)
    if handle is None:
        return (
            f"debug_attach is refused: process {pid} cannot be opened by this server, so whether it "
            "runs as the server's user cannot be checked, and the server does not try when in doubt."
        )
    try:
        same = same_user(handle)
    finally:
        close(handle)
    if not same:
        return (
            f"debug_attach is refused: process {pid} does not run as this server's user (or its user "
            "cannot be read). The debugger can only be attached to a process of the server's own "
            "user: start the server as that user, or use debug_launch."
        )
    handle = open_handle(pid, INJECT_ACCESS)
    if handle is None:
        return (
            f"debug_attach is refused: process {pid} runs as this server's user but may not be "
            "written to (it is elevated and this server is not, or it is protected). Start the "
            "server the way the process was started, or use debug_launch."
        )
    close(handle)
    return None


def interpreter_of(pid: int) -> str:
    """The program ``pid`` runs, if it is a Python interpreter; ValueError otherwise."""
    handle = open_handle(pid, PROCESS_QUERY_LIMITED_INFORMATION)
    if handle is None:
        raise ValueError("it cannot be opened by this server")
    try:
        program = image_path(handle)
    finally:
        close(handle)
    if program is None:
        raise ValueError("its executable cannot be read")
    if not is_interpreter_program(program):
        raise ValueError(
            "it does not run a python executable (an interpreter embedded in another "
            "program cannot drive the attach)"
        )
    return program


def kill(pid: int, start_ticks: int) -> bool:
    """Ends ``pid`` if it is still the process created at ``start_ticks``."""
    try:
        with opened(pid, start_ticks, PROCESS_TERMINATE) as handle:
            return bool(kernel32.TerminateProcess(handle, 1))
    except Gone:
        return False


# --- containing what the server starts --------------------------------------------------------


class Job:
    """A Job Object: every process in it ends when the job is closed or terminated, also when
    the server itself ends without closing it (Windows closes its handles). A limit of one
    process refuses any process the first one tries to start (tests/unit/test_winapi.py)."""

    def __init__(self, *, single_process: bool = False):
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise _error("creating a job object")
        self.handle: int | None = handle
        limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if single_process:
            flags |= JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            limits.BasicLimitInformation.ActiveProcessLimit = 1
        limits.BasicLimitInformation.LimitFlags = flags
        if not kernel32.SetInformationJobObject(
            handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            error = _error("limiting a job object")
            self.close()
            raise error

    def terminate(self) -> None:
        if self.handle is not None:
            kernel32.TerminateJobObject(self.handle, 1)

    def close(self) -> None:
        """Ends every process still in the job."""
        if self.handle is not None:
            handle, self.handle = self.handle, None
            close(handle)


async def start_in_job(job: Job, argv: list[str], **options: Any) -> asyncio.subprocess.Process:
    """Starts ``argv`` already inside ``job``: created suspended, put in the job, then resumed,
    so that it cannot start anything before the job's limits apply to it."""
    flags = options.pop("creationflags", 0) | CREATE_SUSPENDED
    process = await asyncio.create_subprocess_exec(*argv, creationflags=flags, **options)
    handle = open_handle(process.pid, PROCESS_SET_QUOTA | PROCESS_TERMINATE | PROCESS_SUSPEND_RESUME)
    try:
        if handle is None:
            raise _error("opening the started process")
        assert job.handle is not None
        if not kernel32.AssignProcessToJobObject(job.handle, handle):
            error = _error("putting the started process in its job")
            kernel32.TerminateProcess(handle, 1)
            raise error
        if ntdll.NtResumeProcess(handle) < 0:
            kernel32.TerminateProcess(handle, 1)
            raise OSError(0, "resuming the started process failed")
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            process.kill()  # still suspended, or never put in the job
        with contextlib.suppress(Exception):
            await process.wait()
        raise
    finally:
        if handle is not None:
            close(handle)
    return process
