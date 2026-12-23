# PyVoyant
<!-- mcp-name: io.github.matejo-dev/pyvoyant -->

[![CI](https://github.com/matejo-dev/PyVoyant/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/matejo-dev/PyVoyant/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/matejo-dev/PyVoyant/blob/main/LICENSE)
[![matejo-dev/PyVoyant MCP server](https://glama.ai/mcp/servers/matejo-dev/PyVoyant/badges/score.svg)](https://glama.ai/mcp/servers/matejo-dev/PyVoyant)

**Status: alpha.** It is released on PyPI and usable, but young. The tool contract may
change in any minor version before 1.0; the
[changelog](https://github.com/matejo-dev/PyVoyant/blob/main/CHANGELOG.md) lists breaking
changes first. It was run only in the environments named below, and what the contract
takes from documentation without having run it is marked **to verify** there.

Its `observe` profile
reads the thread stacks and the asyncio tasks of a running or stuck Python process, and
places line probes in CPython 3.14 processes. Its `debug` profile is an interactive
debugger. Both are described in the [tool contract](https://github.com/matejo-dev/PyVoyant/blob/main/docs/tool-contract.md).

PyVoyant is one [MCP](https://modelcontextprotocol.io) server that lets an AI
coding agent diagnose a Python process through a single tool contract, instead of
stitching together separate debuggers, stack dumpers and profilers. It is the Python
sibling of [ClrVoyant](https://github.com/matejo-dev/ClrVoyant) (.NET).

## What works today

Linux, and Windows for the processes of the server's own user (see below). The
`observe` profile never suspends the target; only line probes run code in it.

| Tool | What it does |
|---|---|
| `list_processes`, `attach` | Find a Python process and open a session; the session says what this server can do with that target, and why not. |
| `get_stacks` | Every thread's Python stack, optionally with arguments and local variables, read from the target's memory with [py-spy](https://github.com/benfred/py-spy) in its non-stopping mode. Values whose names look like secrets are replaced; that is best-effort and by name only. |
| `list_tasks` | CPython 3.14+: the asyncio tasks of the main thread's event loop, their coroutines and which task waits for which, read with CPython's own reader. Works while the loop is blocked. For hundreds of tasks, one item per distinct stack, with a count. |
| `set_probe`, `get_captures`, `list_probes`, `remove_probe` | CPython 3.14+: capture the local variables and the stack just before a chosen line runs, without stopping any thread, at most once per interval and until a count or a time limit, both enforced inside the target. The probe is injected with `sys.remote_exec`; values are rendered without running the target's own code for them (no `__repr__`, property or method of its classes), and names that look like secrets are replaced. |
| `list_sessions`, `session_status`, `close_session`, `get_instructions` | Housekeeping. Closing a session never ends the process. |

The `debug` profile (`pyvoyant --profile debug`) is an interactive debugger built on
[debugpy](https://github.com/microsoft/debugpy): launch a program or its tests under the
debugger, or attach to a running process, then set breakpoints, step, read frames and
variables and evaluate expressions. It **suspends the target and runs code in it**. It
needs targets on CPython 3.10 or newer (debugpy's own requirement); attaching to a
running process needs CPython 3.14 (or gdb or lldb next to the server on older
versions) and a target in the server's own container, of the server's own user. The
observe tools keep working in a debug session; a probe is neither set nor removed while
the debugger holds the target stopped. debugpy is installed only for this profile (see
below); the observe profile never loads it.

The server must see the target's processes and be allowed to read its memory: run it as
the target's user, or give it `CAP_SYS_PTRACE` (in Kubernetes, a sidecar with
`shareProcessNamespace: true`). Where the kernel's Yama module restricts tracing, as
Ubuntu does by default (`kernel.yama.ptrace_scope = 1`), the same user is not enough
and `CAP_SYS_PTRACE` is needed; there, listing tasks and line probes also need the
server to run the target's CPython version (3.14), so that it reads with its own
interpreter ([ADR-0006](https://github.com/matejo-dev/PyVoyant/blob/main/docs/adr/0006-own-interpreter-acts-on-a-target-of-its-version.md)).
CI runs on such hosts. Listing tasks also needs a server running as root
with `CAP_SYS_CHROOT`, and `CAP_SETUID`, `CAP_SETGID` and `CAP_SETPCAP` for a target of
another user: it starts the target's own interpreter as the target's user, in
the target's filesystem view; line probes need the same, plus a target that has not
disabled remote debugging and, for a target of another user, `CAP_CHOWN`, `CAP_FOWNER` and
`CAP_DAC_OVERRIDE` (all in Docker's default set). Without these it still starts and tells you what is
missing. It runs on CPython 3.11 or newer; targets were read on CPython 3.9, 3.12 and
3.14 ([`tests/integration`](https://github.com/matejo-dev/PyVoyant/tree/main/tests/integration), Docker Desktop on x86-64; `idle` is not
reported for 3.9 targets).

On Windows the server and its targets are the same user on the same machine
([ADR-0005](https://github.com/matejo-dev/PyVoyant/blob/main/docs/adr/0005-windows-same-user-targets.md)), and it needs nothing more: it
reads what that user may read. Processes Windows does not let it open, as other users'
usually are, are not listed; one it may open but not read, such as an elevated process
under a server that is not, is listed without `isPython` and cannot be debugged. A program
started from a virtual environment is two processes, the environment's `python.exe`
and the interpreter it starts: `list_processes` marks only the interpreter, and that is
the one to attach to. Attaching the debugger does not need CPython 3.14 there. Probes
need the server's temporary folder (`TMP`) to be reachable by no other account than that
user, SYSTEM and the Administrators; otherwise `attach` reports them unavailable and names
who else can reach it. What else differs is in the
[tool contract](https://github.com/matejo-dev/PyVoyant/blob/main/docs/tool-contract.md#windows).

```sh
pip install pyvoyant            # the observe profile
pyvoyant --help
pip install "pyvoyant[debug]"   # the debug profile also needs debugpy
pyvoyant --profile debug        # add --allow-auto-attach to debug child processes (see SECURITY.md)
```

To install with every dependency checked against its hash instead, from a clone of
this repository (building the package itself fetches its build backend, hatchling,
without one):

```sh
pip install --require-hashes -r requirements.txt        # or requirements-debug.txt
pip install --no-deps .
```

`pyvoyant` speaks MCP on stdin/stdout; register it in your MCP client as a stdio server.
For a service in Kubernetes, the client can start it in a sidecar of the service's pod
through `kubectl exec -i`: [`examples/kubernetes`](https://github.com/matejo-dev/PyVoyant/tree/main/examples/kubernetes) has the image,
a pod manifest and what was measured with them.

## Articles

- [An agent can guess why your Python service is wrong. Can it check?](https://matejo-dev.github.io/an-agent-can-guess-why-your-python-service-is-wrong-can-it-check/):
  a small bench, 15 agent runs on a live service that answers wrongly, with the code
  alone, with py-spy and with PyVoyant; the data and what weakens it are published with it.
- [sys.remote_exec from a sidecar](https://matejo-dev.github.io/sys-remote-exec-from-a-sidecar/):
  what CPython 3.14's `sys.remote_exec` needed to work from a container next to the
  target, what it cannot do, and what line probes cost.

## Decisions

Architecture decisions are recorded in [`docs/adr/`](https://github.com/matejo-dev/PyVoyant/tree/main/docs/adr). Every tool, its parameters,
its result and what it promises are in [`docs/tool-contract.md`](https://github.com/matejo-dev/PyVoyant/blob/main/docs/tool-contract.md).

## License

[MIT](https://github.com/matejo-dev/PyVoyant/blob/main/LICENSE). PyVoyant runs [py-spy](https://github.com/benfred/py-spy) (MIT) to read
stacks and, in the debug profile, [debugpy](https://github.com/microsoft/debugpy) (MIT,
with bundled components under their own licenses); see
[THIRD_PARTY_NOTICES.md](https://github.com/matejo-dev/PyVoyant/blob/main/THIRD_PARTY_NOTICES.md).
