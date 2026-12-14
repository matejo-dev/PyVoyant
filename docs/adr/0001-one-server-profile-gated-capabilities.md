# ADR-0001: One server, one contract, capabilities gated by profile

- **Status:** Accepted
- **Date:** 2026-12-10

## Context

The capabilities an agent needs to diagnose a Python process exist today as separate
tools: interactive debuggers built on debugpy, out-of-process stack dumpers, the asyncio
introspection added in CPython 3.14, and vendor products that capture snapshots without
pausing. Each has its own way to select a target, its own permissions and its own output.
An agent has to pick among them, install them and translate between them.

CPython 3.14's `sys.remote_exec` makes it possible to inject a line probe into an
unmodified, running process and capture locals and stack without pausing it. The
existing open-source tools do not offer that, but on its own it is a feature, not a
product.

Putting everything behind one always-on tool surface has known costs: the server is as
dangerous as its most dangerous tool, and overlapping tools make agents choose badly.

## Decision

PyVoyant is **one MCP server with one contract**: every capability shares the same target
selection, session model, result shape and error style.

Capabilities are **gated by a profile chosen when the server starts**:

- **observe** — for live services. Reads from outside the process and line probes. It
  **never suspends the target's threads and never runs code supplied by the caller in
  the target; installing a probe runs briefly on the target's main thread.** This is the default for a server deployed next to a running service.
- **debug** — the interactive debugger (launch or attach, breakpoints, stepping,
  expression evaluation). Opt-in, meant for local and development use.

What may widen the server's exposure is likewise allowed or not when the server starts:
a tool call can use only what the start allowed.

## Consequences

- An agent learns one tool, and a status call tells it what the current target and
  profile support, instead of failing late.
- A capability is admitted only if it can share the contract, and never as a second tool
  answering a question an existing tool already answers.
- A security review of a pod deployment has to approve only the observe profile.
- The two engines can interfere (a probe cannot be set while the process is paused at a
  breakpoint); arbitrating that is the server's job, not the user's.
- Installing a probe has to find the code to instrument, which takes the target's main
  thread for a time that grows with its heap. The contract reports the install time of
  each probe and limits how often a probe can be installed.
- The debug profile enters a crowded space; it is there for the coherence of the
  contract, not as the reason to adopt the project.

## Alternatives considered

- **Observation only, decide the debugger later** — the smallest scope, but it gives up
  the single-contract thesis and risks reshaping a published contract when the debugger
  arrives. Rejected.
- **One undivided tool surface** — simplest to explain, but exposes pause and code
  evaluation next to live services, which defeats the safety claim of the probes. Rejected.
- **Add Python to ClrVoyant** — ClrVoyant is deliberately deep on one runtime; a second
  runtime there is the multi-backend abstraction it already rejected. Rejected.
