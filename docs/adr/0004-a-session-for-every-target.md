# ADR-0004: Every target is reached through a session, also when only observing

- **Status:** Accepted
- **Date:** 2026-12-10

## Context

ADR-0001 requires one contract: the same way to select a target in every capability.
The interactive debugger needs a session by nature (a connection, breakpoints, a
stopped or running state). Reading stacks does not: it could take a process id on each
call and keep nothing.

Probes sit in between. They have state that outlives a call (what is installed, what
was captured, when it expires), and they must be removed when the work is over.

What a target supports also differs per process and per deployment: the Python
version, the user it runs as, the privileges the server holds, whether the target
disabled remote debugging.

## Decision

**Every tool that acts on a process goes through a session**, in both profiles. A
session on a running process is opened without touching it; opening it reports, per
capability, whether it works on that target from this server and, if not, why.

Tools take an optional session id. When it is left out and exactly one session is
open, that session is used. With more than one:

- in the observe profile the id is required, because a session that never stops gives
  no ground to pick one, and a probe meant for one worker of a server must not silently
  go to another;
- in the debug profile the session that stopped most recently is used; the id is
  required while none of them has stopped yet.

## Consequences

- One way to select a target across observing and debugging; an observing session can
  later become a debugging one without the agent changing how it addresses the process.
- A target's limits are learned from the first call instead of from a failed one.
- Probes and their captures have an owner; closing the session removes them.
- A single read costs one extra call (open the session first).
- The server keeps state and has to handle a process that exits, or whose id is reused,
  while a session on it is open.
- A server that forks workers is several sessions; nothing groups them.

## Alternatives considered

- **A process id on every observing call, sessions only for the debugger** — the
  shortest path to a single stack dump, but two ways of selecting a target in one
  contract, and no natural owner for probes. Rejected.
