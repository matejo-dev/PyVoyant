# ADR-0002: The server is written in Python

- **Status:** Accepted; superseded in part by [ADR-0006](0006-own-interpreter-acts-on-a-target-of-its-version.md) (on Linux, which interpreter acts on a target)
- **Date:** 2026-12-10

## Context

ClrVoyant, the sibling project, is written in C#. Much of it is language-neutral in
design and directly relevant here: a Debug Adapter Protocol client (debugpy speaks the
same protocol), the session manager, and an HTTP transport with mandatory
authentication. Writing PyVoyant in C# would reuse that code.

Against that: the people who would run PyVoyant locally are Python developers, and the
code injected into a target process is necessarily Python.

## Decision

The PyVoyant server is written in **Python**.

## Consequences

- Installation uses the tools its users already have (pip); no second runtime.
- One language across the server and the injected code, so they can share data shapes
  and be tested together.
- ClrVoyant's code is not reused; its design is.
- The server's own Python version is independent of the target's: what acts on a
  target (the helper that reads tasks or loads probes, the debugger's adapter on an
  attach) is started with the target's own interpreter, which also meets CPython's rule
  that an injected script comes from the same minor version. For the debugger's attach
  this means the server has to share the target's filesystem on Linux. Launching a
  program under the debugger starts it with the interpreter the server is told to use.

## Alternatives considered

- **C#, sharing code with ClrVoyant** — fastest start, but a Python developer would have
  to install .NET to use the tool locally, and the repository would carry two languages.
  Rejected.
