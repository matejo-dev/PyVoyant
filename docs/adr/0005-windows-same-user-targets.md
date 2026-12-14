# ADR-0005: The server runs on Windows, for targets of its own user

- **Status:** Accepted
- **Date:** 2026-12-11

## Context

On Linux the server typically runs as a sidecar container next to a service, reaching
the target through `/proc`, entering its filesystem, and dropping to its user. Most people
who would run an agent against their own Python code work on a developer machine, and
many of those machines run Windows. A server that refuses to start there excludes them.

Every building block the server uses works on Windows for a non-elevated user's own
processes: py-spy, the CPython 3.14 asyncio reader, `sys.remote_exec` for probes, and
debugpy's attach, which there does not need CPython 3.14. The Linux-specific parts of the
server have Windows counterparts: process handles and creation times for identity,
loaded modules for detecting an interpreter, Job Objects for containing the helper and
tying it to the server. The tests that drive real processes on Windows
(`tests/unit/test_winapi.py`, `tests/unit/test_windows_live.py`) check each of these.

On Linux, most of the server's security work exists because the server and the target
are different users in different filesystems: the helper that runs the target's
interpreter must not carry the server's privileges into the target's files.

## Decision

**The server supports Windows from its first public release, for targets that run as
the server's own user on the same machine.** Processes of other users, and elevated
processes when the server is not elevated, are out of reach: Windows usually does not
let the server open another user's process at all, so it is not listed; one it may open
but not read is listed as undecided, and the tools that need more say why, as on Linux.

- The Linux-specific parts sit behind one boundary per platform: listing and identifying
  processes, starting the helper next to a target, the directory shared with a probe,
  the debugger's attach rule, and ending processes. Code above that boundary (tools,
  sessions, readers, the probe agent) stays the same on both.
- A process's identity is its id plus its start time on both platforms; the start time
  is opaque above the boundary.
- Windows APIs are called through `ctypes`; no new dependency.
- macOS is deferred. The boundary leaves room for it as a third implementation.

## Consequences

- With the server and the target as the same user, the helper cannot gain privilege on
  Windows: it does nothing the user could not do. Its containment (no child process,
  ending with the server) uses a Job Object.
- A venv's `python.exe` is a launcher, not the interpreter: listing must mark only the
  process that loaded the interpreter as Python, or every reader fails on the launcher.
- Attaching the debugger to a running process is not limited to 3.14 on Windows:
  debugpy injects a DLL of its own. The tests attach on every CPython CI runs there,
  3.11 to 3.14; 3.10, debugpy's minimum, is not run. The contract states the difference
  from Linux.
- CI runs the unit tests on Windows too, on CPython 3.11 to 3.14; there the live tests
  start real target processes, without containers.
- Coverage is held to 95% by one report that combines every Linux and Windows run, the
  Win32 module included: each line has to run somewhere. Each Linux version's own
  report, without that module, is held to 93%: the Windows branches of shared modules
  cannot run there, and leave CPython 3.11 at 94% (measured in `python:3.11-slim`).
  Windows has no threshold of its own: the debugger's detailed tests are Linux's, and
  Windows alone covers 79%.

## Alternatives considered

- **Linux first, Windows in a later release** — an earlier first release, but it
  leaves out the developer machines where most people would first run an agent against
  their own code. Rejected in favour of a first release that already serves developers
  on Windows.
- **Also other users' and elevated processes on Windows** — covers Windows services, but
  needs its own security analysis of running another user's interpreter and of the
  shared directory's permissions, for a case rarely seen with Python on Windows.
  Rejected for now.
- **`psutil` for process access** — portable listing, but the Job Objects need `ctypes`
  anyway, and it adds a compiled dependency to lock and attribute. Rejected.
