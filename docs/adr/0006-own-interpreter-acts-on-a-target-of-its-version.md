# ADR-0006: The server's own interpreter reads and injects into a target of its CPython version

- **Status:** Accepted
- **Date:** 2026-12-14
- **Supersedes in part:** [ADR-0002](0002-server-written-in-python.md) (what acts on a target
  is started with the target's own interpreter) and [ADR-0003](0003-outside-reads-py-spy-and-stdlib.md)
  (the task reader runs as the target's own interpreter), on Linux.

## Context

Listing asyncio tasks and installing probes read or write the target's memory from
another process: the standard library's reader, and `sys.remote_exec`. Both must run in
an interpreter of the target's CPython version, inside the target's filesystem view: they
find the target's interpreter by the paths in its memory map. Until now that interpreter
was the target's own, started as a peer of the target: its user, no capability the
target lacks. The program belongs to the target, so it must not run with more.

The kernel's Yama module, when `kernel.yama.ptrace_scope` is 1 or more, lets a process
read another of the same user only if it is that process's ancestor or holds
`CAP_SYS_PTRACE` (kernel documentation, `Documentation/admin-guide/LSM/Yama.rst`). It is 1
by default on Ubuntu, and so on GitHub's hosted runners: there the peer, which holds no
capability, was refused, and tasks and probes failed for every target; with the setting
at 0 the same tests passed (CI runs of 2026-12-14). Thread stacks were not affected: py-spy
runs in the server, which holds `CAP_SYS_PTRACE`.

Measured once, in Docker on x86-64 (CPython 3.14.10 in the server's container, the target
in its own container sharing the PID namespace): the server's interpreter read the tasks
of a 3.14.10 target and of a 3.14.0 target, and `sys.remote_exec` ran a script in both,
once it had entered the target's filesystem view. Without entering it, the read failed
for the 3.14.0 target and `sys.remote_exec` refused a script path it could not see.

## Decision

**On Linux, when the server's own CPython is the target's major and minor version and the
server holds `CAP_SYS_CHROOT`, `CAP_SETUID`, `CAP_SETGID`, `CAP_SETPCAP` and
`CAP_SYS_PTRACE`, the task reader and the probe injection run in the server's own
interpreter, not in the target's.** The launcher (`pyvoyant.peer --reader`) enters the
target's filesystem view, takes the target's user and groups as the peer does, and keeps
one capability, `CAP_SYS_PTRACE`, in every set; the modules the code uses are imported
before the switch and nothing is imported after it. Otherwise the target's own
interpreter runs as before.

The check that asks whether the target's interpreter was built with remote debugging
still runs in the target's own interpreter: only that interpreter can tell how it was
built, and the check reads no memory, so Yama does not refuse it.

## Consequences

- Tasks and probes work where Yama restricts tracing, for a server running the target's
  CPython version with `CAP_SYS_PTRACE`. A server of another version still uses the
  target's interpreter there, and is refused: the error names Yama and the way out.
- In that case no program of the target is run to read or inject: the code runs in a
  program the server installed. What reads the target's memory and the files of its
  interpreter holds `CAP_SYS_PTRACE`, as py-spy already does in the server: a flaw in
  CPython's reader exploited by a hostile target would give that capability, in the
  server's PID namespace.
- The server's own Python version stops being independent of the target's for these two
  tools where Yama restricts tracing. The sidecar image of `examples/kubernetes` runs
  CPython 3.14, the version tasks and probes need.

## Alternatives considered

- **Give the peer `CAP_SYS_PTRACE`.** Rejected: the peer runs the target's program, which
  the target's user can replace; holding that capability, it could trace the server.
- **Report the limit and ask for `ptrace_scope` 0.** Rejected as the only answer: it lowers
  a protection for every process of the node, and on managed Kubernetes it is often not
  the user's to change.
- **Enter the target's mount namespace instead of its root.** Not needed: the root is
  enough for the reader to find the target's files, and entering a namespace takes
  `CAP_SYS_ADMIN`.
