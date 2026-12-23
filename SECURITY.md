# Security policy

## What this software is

PyVoyant is a diagnosis tool exposed to an AI agent. **By design** it injects code into
running Python processes and reads their variables and call stacks. Anyone who can drive
it has code execution and memory disclosure on the target. That capability is the
product, not a vulnerability.

The project is **alpha**. In its default `observe` profile the server
([src/pyvoyant](src/pyvoyant)) lists processes and reads thread stacks, local variables
and asyncio tasks from a target's memory; it suspends nothing. Its one injection is for
line probes: a small loader, scheduled with `sys.remote_exec`, that runs the probe agent
([src/pyvoyant/agent.py](src/pyvoyant/agent.py)) inside the target, as the target's own
code. The agent imports only the standard library and runs no Python code of a captured
value: it reads it with the methods of the built-in types. Requests and captures pass
through a directory in the target's `/tmp` with a random name per session, owned by the target's user with owner-only access; the server
reads back what it finds there as untrusted, without following links. To list tasks,
and to schedule the loader, the server runs code next to the target. When its own
CPython is the target's version and it holds `CAP_SYS_PTRACE` and what the switch below
needs, that code runs in the
server's own interpreter, switched to the target's filesystem view and user and holding
`CAP_SYS_PTRACE` alone: it reads the target's memory as py-spy does, so a flaw in
CPython's reader that a hostile target could exploit would give it that capability
([ADR-0006](docs/adr/0006-own-interpreter-acts-on-a-target-of-its-version.md)). Otherwise
the server starts the **target's own interpreter**, which is the target's software: that helper is
switched to the target's user, groups and capabilities before it starts, cannot gain
privilege on exec, and gets an empty environment; its output is size-limited and
validated as untrusted ([src/pyvoyant/peer.py](src/pyvoyant/peer.py)). A helper holding
more privilege than its target is a vulnerability worth reporting. The helper can start
no process or thread, except for a root target, which the kernel exempts from that
limit. It is still confined like the server's container (seccomp, AppArmor or SELinux,
cgroup, network namespace), not like the target's: run the server at least as confined
as the processes it inspects, and read the tasks of a root target only if you trust it
as much as the server's container. The server has no authentication of
its own: it speaks MCP on stdin/stdout, so whoever can start it or write to its input
can read whatever its user and capabilities let it read. Values whose variable name is
on a list (`password`, `token`, ..., extendable with `--redact`) are replaced before they are returned; that
is best-effort, by name only, and **not a privacy control**. Command lines of other
processes are returned only when the server is started with `--allow-command-lines`.

The `debug` profile, started only with `--profile debug`, is different on purpose: it
**suspends the target and runs code in it** (debugpy's debugger is loaded into the
process, `evaluate` executes arbitrary expressions there, and reading a value or an
exception runs the target's own `__repr__`, property getters or `__str__`). Its values
are **not redacted**. A program it launches inherits the server's environment, plus the variables
the caller passes. It attaches only to a process of the server's own user, in the
server's own container (same mount and network namespace and root), running a
`python` executable. debugpy's adapter runs as a child of the server and talks to it
over pipes, and dies with the server however the server ends; a launched program ends
with it. Everything else debugpy does goes over **loopback ports of the server's
network namespace**, which any local process there can reach:

- The debugged process (and, for an attach, debugpy's injector) connects back to the
  adapter and proves itself with a random token. debugpy passes that token **on the
  command line** of those processes, where any local user can read it in
  `/proc/<pid>/cmdline` unless `/proc` is mounted with `hidepid`. It keeps out only
  processes that cannot read those command lines.
- For a launch, the adapter also listens for its launcher process and takes the first
  connection, without a token (from debugpy's source; not raced here).
- The adapter's listener for debugger clients takes connections without any
  authentication, and debugpy offers no way to require one (version 1.8.22, read in its
  source). The server switches it off, except for sessions started (or restarted) while
  `set_auto_attach` is on, which debugpy needs to follow child processes; turning
  `set_auto_attach` off does not close the listeners of sessions that already have one.
  `set_auto_attach` can be turned on only if the server was started with
  `--allow-auto-attach`: whoever starts the server decides, not a tool call. A child process reported through these ports becomes a session
  only if it really descends from the launched process.

Run the `debug` profile only where every local process in its network namespace is
trusted as much as the server.

On Windows the server serves only processes of its own user
([ADR-0005](docs/adr/0005-windows-same-user-targets.md)), so it gains nothing that user
lacks. The helper is the target's own `python.exe` run as that user, in a Job Object that
lets it start no other process, with an environment holding only `SYSTEMROOT`. The probe
directory is made in the user's temporary folder and inherits its access: any process of
the same user can reach it, and probes are offered only when no other account but SYSTEM
and the Administrators can (otherwise `attach` names who can, and `TMP` can point the
server to another folder). Windows has no network namespace:
debugpy's loopback ports, and the tokens on the command lines of the processes it
starts, are within reach of **every user of the machine** where Windows lets them open
those processes. Run the `debug` profile there only on a machine whose users are all
trusted as much as the server's, and leave `--allow-auto-attach` off on a shared one.

[docs/tool-contract.md](docs/tool-contract.md) marks what has not been measured as **to
verify**; **nothing in this policy should be read as if those items were.**

## Supported versions

Fixes go into the `main` branch and the next release; only the latest release on PyPI
is supported. Reports are accepted against it or against `main`.

## Reporting a vulnerability

Please report privately through GitHub's private vulnerability reporting: open the
repository's **Security** tab and choose **Report a vulnerability**
(<https://github.com/matejo-dev/PyVoyant/security/advisories/new>). Do not open a public
issue or pull request for a suspected vulnerability.

Include the version (`pyvoyant --version`) or the commit, the platform, the Python version of the target, and steps to
reproduce. This is a small open-source project maintained on a best-effort basis: there
is no response-time guarantee, but reports are read and taken seriously.

## What counts as a vulnerability

- A way for a party who could **not** already run code as, or trace, the target process
  to cause code execution, file access or data disclosure through this repository's code.
- Injected code or its files being left writable or replaceable by another user on the
  target, so that a third party can change what the target executes.
- A weakness in the repository's build or CI configuration that lets an outside
  contributor obtain write access or secrets.

## What does not count

- A caller who holds the required capabilities using the code to inject into, or read
  from, a process: that is the intended capability.
- Returned values containing secrets or personal data: the server redacts by variable
  name only, and says so. A listed name that is **not**
  redacted by the server is a bug worth reporting, privately if it exposes real data.
- Resource use or slowdown of the target caused by a probe placed by an authorized caller.
- Vulnerabilities in third-party components (CPython, py-spy, debugpy, the container
  images used by the tests) that this code does not make worse. Please report
  those upstream.
