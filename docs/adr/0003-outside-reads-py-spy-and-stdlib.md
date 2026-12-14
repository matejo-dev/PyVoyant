# ADR-0003: Reads from outside the process use py-spy and the standard library's reader

- **Status:** Accepted; superseded in part by [ADR-0006](0006-own-interpreter-acts-on-a-target-of-its-version.md) (on Linux, which interpreter acts on a target)
- **Date:** 2026-12-10

## Context

Code injected into a target with `sys.remote_exec` runs only on its main thread and only
while that thread executes Python. A process that is stuck is exactly the one that
cannot be asked anything: its stacks have to be read from outside, from its memory.

Three existing readers were tried once from a separate container against a deadlocked
process on CPython 3.9, 3.12 and 3.14 (x86-64, Docker Desktop); only py-spy's results are
repeated by this repository's tests:

- **py-spy 0.4.4** returned every thread's stack, thread names and local variables on
  all three versions, also without stopping the target.
- **PyStack 1.7.2** failed on 3.12: it resolves the target's libraries by path in its
  own filesystem, not the target's.
- **The standard library's reader** (`_remote_debugging`, `python -m asyncio ps`)
  exists only from 3.14, returns no local variables and no thread names, and has to be
  run as the target's own interpreter. It is the only one that knows asyncio tasks, and
  it reads them while the event loop is blocked.

## Decision

- **Thread stacks and their local variables** are read with **py-spy**, always in its
  non-stopping mode.
- **The asyncio task graph** is read with the **standard library's reader**, run as the
  target's own interpreter inside the target's filesystem view, on CPython 3.14 and
  later.

py-spy is a dependency installed from PyPI, pinned by version and hash, and listed in
the third-party notices (MIT licence).

## Consequences

- Stack reading is available on every CPython version py-spy supports, including the
  versions where probes are not (older than 3.14). The integration tests read a hung
  target on CPython 3.9, 3.12 and 3.14 (`tests/integration`).
- The two readers answer different questions and never the same one, so they do not
  become two tools for one question.
- Support for a new CPython release in stack reading arrives when py-spy supports it,
  not before. The server reports that as a missing capability of the target rather
  than failing.
- py-spy is a native binary: the server can only run where a py-spy build exists. The
  0.4.4 release publishes builds for Linux and Windows on x86_64 and arm64, among
  others (file list on PyPI).
- Reading without stopping means a thread that is running can be seen mid-change. The
  contract says so.

## Alternatives considered

- **Standard library only** — no third-party dependency, but nothing on targets older
  than 3.14 and no local variables. It would leave the observe profile empty for most
  Python in production today. Rejected.
- **A reader written for this project** — full control, but it means decoding CPython's
  internal structures for every version and keeping up with each release, which is the
  work py-spy already does. Rejected.
- **PyStack** — also reads native frames and core files, but failed from a separate
  container on 3.12. Rejected.
