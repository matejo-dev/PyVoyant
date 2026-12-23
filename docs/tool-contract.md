# Tool contract

This page is the contract of the server's tools, as
[ADR-0001](adr/0001-one-server-profile-gated-capabilities.md) requires: every tool of both
profiles (the 12 `observe` tools and the 24 tools of the [`debug` profile](#debug-profile)),
its parameters, its result and what it promises. A change of behaviour changes this page
in the same commit.

A statement about how a target behaves is one of:

- **measured**: a test in this repository shows it, named where it applies; a few
  statements say *measured once* instead: they were observed on the setup below, and
  no test in this repository repeats them;
- **design**: a commitment that no test exercises;
- **to verify**: taken from documentation or source code, never run here.

The shape follows [ClrVoyant](https://github.com/matejo-dev/ClrVoyant)'s tool reference
where the concept is the same; every difference is listed under
[Differences from ClrVoyant](#differences-from-clrvoyant).

## Profiles

The profile is chosen when the server starts and cannot be changed by a tool call.

| Profile | Tools | Promise |
|---|---|---|
| `observe` (default) | 12 | Never suspends the target's threads. Never runs code supplied by the caller in the target. |
| `debug` | the 12 above + 24 | Adds the interactive debugger: pause, step, evaluate. For local and development use. |

A tool that does not belong to the running profile is **not listed** by the server; it
is not a tool that refuses. A reviewer of a deployment can read the tool list and see
that nothing in it pauses or evaluates.

What the `observe` promise does **not** say:

- Installing a probe runs briefly on the target's main thread. Finding the
  code to probe took 2–3 ms among 11 000 objects and 124–148 ms among 3 million, during
  which that thread did nothing else (see [Safety limits](#safety-limits)); the time
  grows with the size of the heap.
- The profile limits which tools exist, not which privileges the server holds. A server
  able to install probes holds the same privileges a debugger would need.
- The server runs the target's own interpreter as a helper (for `list_tasks` and for
  probes). That program and what it loads at startup belong to the target, so the
  helper runs as a **peer of the target**: its user, its groups, no capability the
  target lacks, no way to gain privilege on exec, an empty environment, and Python's
  isolated mode (see [`list_tasks`](#observe-reading-from-outside)). A helper running
  as root would execute a file planted by the target's user, and one started for a root
  target could keep a capability the target does not have (measured once). The check
  that the target was built with remote debugging always runs it, also in the case below.
- On Linux, when the server's own CPython is the target's major and minor version and the
  server also holds `CAP_SYS_PTRACE` and what the switch needs (`CAP_SYS_CHROOT`,
  `CAP_SETUID`, `CAP_SETGID`, `CAP_SETPCAP`), the task reader and the probe injection run in the
  **server's own interpreter** instead ([ADR-0006](adr/0006-own-interpreter-acts-on-a-target-of-its-version.md)):
  the launcher makes the same switch into the target's filesystem view, user and groups,
  but keeps `CAP_SYS_PTRACE`, and only it, and runs no program of the target. Where the
  kernel's Yama module restricts tracing (`kernel.yama.ptrace_scope` 1 or more, Ubuntu's
  default), it is the only way they work: a process of the target's user may read the
  target only holding `CAP_SYS_PTRACE`, which the target's interpreter must not hold. CI
  runs on hosts with `ptrace_scope` 1 (`tests/integration`, `tests/unit/test_peer_switch.py`).

Platform: on Linux, measurements were made on x86_64 with glibc, in containers on
Docker Desktop (kernel 5.15), with the GIL; the CPython versions are named where they
matter. Windows is supported for targets of the server's own user; what differs there is
under [Windows](#windows). Other platforms, musl, free-threaded builds and
subinterpreters are unsupported until measured.

Transport and authentication are not part of this page. The server starts on stdio; a
network transport, when added, will require authentication, and anyone holding its
credential sees every session and every capture.

## Conventions

- **Sessions.** A session is the server's handle on one target process
  ([ADR-0004](adr/0004-a-session-for-every-target.md)). Every tool that acts on a target
  takes an optional `sessionId`. With exactly one session it may be omitted. With more
  than one it is **required** in the `observe` profile; in the `debug` profile, omitted
  means the session that stopped most recently, as in ClrVoyant, and is an error if none
  has stopped yet. An error caused by a
  missing `sessionId` lists the ids to choose from.
- **One process per session.** A server that forks workers (gunicorn, uvicorn with
  workers) is several processes: one session each, and one call per session. Nothing
  groups them.
- **Identity.** A session is bound to a process id **and** that process's start time.
  When they no longer match, the session becomes `Exited`; a process that reuses the id
  is a different target and needs a new session. The check and the operation that
  follows it are not atomic: a process that exits and whose id is reused in between can
  be read once under the old session. A process is only ever signalled through a
  handle that cannot be reused.
- **Results** are JSON text, or plain text where a tool returns a single word or message
  (`"closed"`, `"on"`, the playbook). Property names are camelCase; `null` properties are
  omitted. Enum values are PascalCase words. Times are ISO-8601 in UTC.
- **Waiting tools** (`set_probe`, `get_captures`, `continue`, `step_*`,
  `wait_for_any_stop`) block until the thing they wait for happens or `timeoutMs`
  passes. A timeout is a result, not an error. The debugger's own acknowledgement of a
  `continue` or step has a separate limit of 30 s (see [What ends a debugger](#lifecycle)).
- **Cancellation.** A client that cancels a call releases the wait and leaves the
  session usable. Cancelling does not undo what was already sent to the target.
- **Words.** The *helper* is the target's own interpreter, started by the server through
  its *launcher* (`pyvoyant.peer`) as a peer of the target, to read asyncio tasks or to
  schedule a probe; the launcher's `--reader` mode runs the same code in the server's own
  interpreter instead (above). The *loader* is the small script the helper schedules in the target
  with `sys.remote_exec`; it starts the *agent*, the code that installs and runs probes
  inside the target. The target's *filesystem view* is its root directory as the target
  sees it (`/proc/<pid>/root` on Linux). debugpy's own launcher, injector and adapter are
  always called debugpy's.
- **Hints.** Every tool declares the MCP read-only / destructive / idempotent hints and
  `openWorld=false`. Below, `RO` marks read-only tools, `D` destructive, `I` idempotent;
  a tool marked neither is non-destructive and non-idempotent.

### Errors

A tool that fails returns an MCP error result (`isError: true`) whose content is a
message that says what to do next, for example `Session 's1' is stopped in the
debugger: a probe cannot be set while it is. Resume it first (continue), then try again.` A capability the target does not support
fails with the same `reason` that `session_status` reports for it. A parameter out of
range is an error result. The ranges: `max` 1-1000 and `offset` 0 or more on every
page; `maxFrames` (`get_stacks`) and `levels` (`get_callstack`) 1-1000, `startFrame` 0
or more; `maxCaptures` 1-1000, `intervalMs` 100-3600000 and `ttlMs` 1-3600000
(`set_probe`); `timeoutMs` 0-600000 on `set_probe` and `get_captures`, 0-3600000 on the
debug tools; `maxChars` (`get_output`) 1-65536. Messages never contain captured values. Anything the server
did not foresee is prefixed with the exception type; the stack trace goes to the server
log only.

### Paging

Tools that return a list return a page, except `list_processes`, `list_sessions`,
`list_breakpoints`, `get_threads`, `get_callstack` and `get_scopes`, which return a plain
array, and `get_captures`, which has a cursor of its own:

```json
{ "items": [ ... ], "total": 412, "truncated": true, "nextOffset": 100 }
```

`max` (1-1000) and `offset` (default 0) select the page. `nextOffset` is present exactly
when `truncated` is true. `total` is omitted when it cannot be counted.

`get_stacks` and `list_tasks` read a process that keeps running: **each call is a new
read**, returned with its `readAt` time, and an offset is a position in that read only.
Their default `max` is sized so that one call normally returns everything.

**Which moment a result refers to.** `readAt` is taken when the read ends, on the
server's clock (UTC), in whole seconds. A read is a window, not an instant: the target
runs while it is read, and `get_stacks`' reader, py-spy 0.4.4 in its non-stopping mode,
reads the threads one after another (from its source, `PythonSpy::_get_stack_traces`;
not measured). A read shows where each thread or task was during that window, **not for
how long**: two reads with the same frames are consistent with a thread or task still
waiting there, and do not show that nothing happened in between, since it can have moved
on and come back to the same line. A capture's `time` is taken in the target, on its
clock; the target runs on the server's host (the server has to see its processes).
`get_captures` does not use offsets at all (see there).

### Values read from a target

No `observe` tool calls a method of a value in order to show it. What is shown depends
on where the value is read from.

**By `get_stacks`, from the target's memory** (py-spy 0.4.4, read back from a running
process in `tests/unit/test_stacks_live.py`): `str`, small `int`, `float`, `bool` and
`None` by value; a `dict`, `list` or `tuple` of `str` and `int` as one rendered string; class
instances, `bytes` and `set` as type and address only; an integer too large for the
reader as `+bigint` (or `-bigint`, not tested). Nothing runs in the target.

**By a probe, inside the target** (tested in `tests/unit/test_agent.py`):

- a value is rendered by value only if its type is *exactly* a built-in one (`int`,
  `float`, `bool`, `None`, `str`, `bytes`, `list`, `tuple`, `dict`, `set`,
  `frozenset`), using that built-in type's own methods; a subclass is treated as any
  other object, with the exceptions below (the standard library's money and time types,
  and what a subclass of a container holds). A container is walked element by element
  under these same rules: its own text rendering, which would call the elements' methods,
  is never used;
- an `int` beyond 4000 bits shows as `+bigint` or `-bigint`, like `get_stacks` shows
  one too large for its reader; the digits of a smaller one are cut at 200 characters;
- the standard library's money and time types are rendered by value too
  ([ADR-0007](adr/0007-probes-show-standard-money-and-time-types.md)): `decimal.Decimal`,
  and `datetime`'s `date`, `time`, `datetime`, `timedelta` and `timezone`, as Python
  writes them (`Decimal('0.19')`, `datetime.date(2026, 12, 16)`), and a
  `zoneinfo.ZoneInfo` by its key. Only what the interpreter implements in C for exactly
  these types is used, and the agent imports none of these modules into the target: a
  subclass, a class of the target that has the same name, and the pure Python fallbacks
  of these modules are any other object. A time zone is read as stored and rendered
  under these same rules, never asked for its offset or its name: one written in Python
  (as pytz and dateutil have) shows its type and stored attributes, and the name given
  to a `timezone` is not shown. A `Decimal` is cut at 200 characters. Showing one reads
  the decimal context of the thread that runs the probed line, which creates that
  context, a copy of `decimal.DefaultContext`, if the thread had none: what the
  thread's first decimal operation would do;
- any other object shows its type name and the attributes stored in its instance
  dictionary or slots, read without attribute lookup;
- an instance of a subclass of `list`, `tuple`, `dict`, `set` or `frozenset` also shows,
  after its type name, what it holds
  ([ADR-0008](adr/0008-probes-show-what-container-subclasses-hold.md)):
  `<defaultdict {'a': 1}>`, `<Counter {'a': 2, 'b': 1}>`. It is read with the built-in
  type's own methods, never the subclass's, so it is what the object stores, not what
  its methods would answer, and in the order the built-in type keeps: an `OrderedDict`
  reordered with `move_to_end` still shows the order of insertion. A named tuple shows
  its values under the names its class lists in `_fields`:
  `<Pair base='EUR', quote='SEK'>`. A `collections.deque` shows as `deque([1, 'x'])`,
  recognised and read like the money and time types above; a subclass of it shows no
  content;
- code the target itself registered process-wide can still run while a capture is
  taken: audit hooks, signal handlers, finalizers run by the garbage collector. The
  contract cannot prevent that and does not claim to.

**Bounds.** In a probe's captures strings are cut at 200 characters, containers at 10
entries, nesting at 2 levels. In `get_stacks` the reader decides what it renders, and the
server cuts the text of each value at 200 characters: seen with py-spy 0.4.4, a string was
cut at 128 characters, a dict of 30 entries after about 12, while a list of 30 items and a
deeper nesting came whole. In both, a frame shows at most 50 variables and a cut is marked.
A result larger than 256 KiB is cut at a whole item and reported as `truncated`.

**Redaction, both sources.** A variable, attribute or dictionary key is redacted when
its name, lower-cased and with `-` and `_` removed, contains one of the entries of the
redaction list (`password`, `passwd`, `secret`, `token`, `apikey`, `authorization`,
`cookie`, `credential`, `privatekey`); its value becomes `"<redacted>"`. The list can be
extended when the server starts (`--redact`); no tool parameter turns redaction off.
In a probe's captures a key is a name when it is a `str`, a `bytes` (a raw HTTP header's
name) or an instance of a subclass of either (a `StrEnum` member).
**Redaction is best-effort and by name only. It is not a privacy control:** a secret
held under an ordinary name (`dsn`, `s`, an element of a list, or a name and value paired
in a tuple, as ASGI passes headers) is returned as it is.
For `get_stacks`, a container arrives as one rendered string whose structure cannot be
recovered reliably: if a listed name appears anywhere in it, the whole value is redacted.

## Onboarding

| Tool | Parameters | Returns |
|---|---|---|
| `get_instructions` `RO` | none | The playbook for the running profile as text: typical loop, tool order, gotchas. Also sent as the MCP server instructions. |

## Targets and sessions (both profiles)

| Tool | Parameters (default) | Returns / semantics |
|---|---|---|
| `list_processes` `RO` | `pythonOnly` (true) | Array of `{ pid, parentPid, name, isPython?, user, commandLine? }`. `isPython` is decided from what the process has mapped (an interpreter binary or library), not from its name, so gunicorn and uwsgi workers count, and so does a process whose Python was replaced on disk by an upgrade (reading its stacks and tasks, probes and `debug_attach` are then unavailable, with the reason, until it is restarted). It is absent when the server is not allowed to look (see below); `pythonOnly` leaves out only the processes known not to be Python. `user` is the name the target's own user database gives, or the number when that cannot be read. `commandLine` can contain secrets passed as arguments: it is present only if the server was started with `--allow-command-lines`, in either profile. It is cut at 1000 characters (`...` marks the cut) and absent when unreadable. |
| `attach` `I` | `pid` | `SessionInfo`. Opens a session on a running Python process and reports what it supports. **Does not touch the process**: no ptrace attach, no injection. Called again for a process that already has a session, it returns that session, with its `capabilities` as last checked: `session_status` checks them again. |
| `list_sessions` `RO` | none | Array of `SessionInfo` without `capabilities`. |
| `session_status` `RO` | `sessionId?` | `SessionInfo`, with `capabilities` checked again now (of an exited process, as last checked). |
| `close_session` `D` | `sessionId?`, `terminate?` (bool) | `"closed"`, or a message naming the probes that could not be removed yet (see [Probe lifecycle](#probe-lifecycle)) and when they end on their own. Detaches the debugger if one is attached. A process the server **launched** is killed, with its process group (on Windows, with every process it started: from debugpy's source), and so is a child process that `set_auto_attach` made a session of; a process it attached to keeps running. `terminate=true` ends that one too; `terminate=false` is refused for a launched one. Both are rejected in the `observe` profile. |

**When the server cannot tell** (`tests/integration`), it says "unknown" rather than
guessing:

- A server that runs as another user without `CAP_SYS_PTRACE` cannot read a process's
  mappings, its executable link or its files (`Permission denied`; root server, uid 1000
  target). Such a process is listed without `isPython`, and `attach` opens a session
  whose `stacks` capability carries the reason.
- On CPython 3.9 py-spy 0.4.4 has no OS thread id and reports every thread as active,
  including one blocked forever on a lock. `idle` is the state of the OS thread, so it is
  absent whenever `osThreadId` is.

`SessionInfo`:

```json
{
  "sessionId": "s1", "pid": 4711, "startedAt": "2026-12-10T09:14:03Z",
  "mode": "Observe", "state": "Running",
  "python": { "version": "3.14.2", "user": "app" },
  "capabilities": {
    "stacks":   { "available": true },
    "tasks":    { "available": true },
    "probes":   { "available": false, "reason": "Remote debugging is disabled in the target (PYTHON_DISABLE_REMOTE_DEBUG is set)." },
    "debugger": { "available": false, "reason": "The server runs with the observe profile." }
  }
}
```

- `mode` is `Observe` (no debugger attached) or `Debug`.
- `python.version` is absent until a read of the target has worked.
- `state` is `Starting`, `Running`, `Stopped`, `Exited` or `Faulted`. `Running` means
  "not stopped by this server": a deadlocked process is `Running`. An `Observe` session
  is only ever `Running` or `Exited`. `stop` (`{ file?, line?, reason?, threadId? }`)
  is present while `Stopped`; `exitCode` once known.
- `capabilities` states, per capability, whether it works **on this target from this
  server**, and if not, why and what would change it. `available: true` means the
  checks that can be made without touching the target passed, at that moment: it is
  not a guarantee for the next call.

What decides each capability:

| Capability | Needs | Basis |
|---|---|---|
| `stacks` | The server can read the target's memory, and the reader supports the target's CPython version. The reader is py-spy 0.4, the one installed next to the server's interpreter; one found on `PATH` instead is asked its version and refused if it is another (`tests/unit/test_stacks.py`). **Decided by trying one read at `attach`**, not predicted. | On a kernel without the Yama module it works as root with `CAP_SYS_PTRACE` (`tests/unit/test_stacks_live.py`, `tests/integration`) and as the target's own user with no capability (measured once). The kernel's rule has more inputs, which is why the server tries: a target that made itself undumpable (`prctl(PR_SET_DUMPABLE, 0)`) was refused to its own user and to root without `CAP_SYS_PTRACE`, and read by root with it (measured on a kernel without Yama; the last case in `tests/unit/test_stacks_live.py`). Yama's stricter modes and seccomp filters other than Docker's default: **to verify**. |
| `tasks` | CPython 3.14+; either the server's own CPython of the target's major and minor version with `CAP_SYS_PTRACE` (its own interpreter reads, [ADR-0006](adr/0006-own-interpreter-acts-on-a-target-of-its-version.md)), or a target started as `python` (not embedded in another program, such as uWSGI) whose own interpreter is runnable inside its filesystem view, and where Yama restricts tracing only the first; a server running as root with `CAP_SYS_CHROOT`, `CAP_SETUID`, `CAP_SETGID` and `CAP_SETPCAP` (all in Docker's default set), plus `CAP_SYS_PTRACE` when the target runs as another user (to enter its filesystem view: see [`list_tasks`](#observe-reading-from-outside)); a target in the server's user namespace; that user allowed to read the target's memory. Also tried at `attach`. | `tests/integration`, `tests/unit/test_peer.py`, `tests/unit/test_peer_switch.py`, with every capability listed; only `CAP_SYS_PTRACE` is also tested absent, the others are what the launcher uses. |
| `probes` | Everything `tasks` needs, and in every case a target started as `python` whose own interpreter is runnable inside its filesystem view (only it can tell whether it was built with remote debugging; that check reads no memory), plus: a directory the target's user can write and, when the target runs as another user, `CAP_CHOWN`, `CAP_FOWNER` and `CAP_DAC_OVERRIDE` (in Docker's default set) to hand that directory to its user and still use it; remote debugging not disabled in the target (`-X disable-remote-debug`, `PYTHON_DISABLE_REMOTE_DEBUG`, or a build without it); a free `sys.monitoring` tool id. | See below. |
| `debugger` | The `debug` profile; for a running process, see [`debug_attach`](#lifecycle). | See below. |

**The `debugger` capability.** In the `debug` profile `debugger` is
`available: true` for a session that has a debugger. For any other session it is
decided without touching the process, by the rules of `debug_attach`: the target's user,
mount and network namespace and root must be the server's; its executable must be a
`python` binary (a renamed copy of the interpreter is refused, because debugpy has to be
run with the target's own interpreter); its CPython must be 3.10 or later, and 3.14
or later unless `gdb` is installed next to the server; and where the kernel's
Yama module restricts tracing, the server must hold `CAP_SYS_PTRACE` (the process that
injects the debugger is never the target's ancestor; with `ptrace_scope` 3 nothing may
attach). The `reason` is the
error text `debug_attach` would return. Whether the target has remote debugging
switched off is not part of this check (`probes` says so when it is): that attempt
fails at once (see the notes under [Lifecycle](#lifecycle)).

All of this is measured with the server in the target's process-id namespace (a
sidecar sharing it). A server that sees the target under a different process id, as from
the host, is unsupported.

Three conditions cannot be checked up front, and show only on the probe itself
(`Pending`, or `Ended` with `Failed`): whether the target's main thread is executing
Python; whether the target has an audit hook that refuses injected scripts; and whether
the server may *write* to the target's memory, which injection needs and reading does
not prove.

**The `probes` capability.** `probes` is decided in this
order, and the first failing check is the reason: a target older than CPython 3.14
(`Line probes need CPython 3.14 or newer; this target runs 3.12.8.`); remote debugging
disabled, read from the target's command line and environment; the helper that
schedules the probe's loader, started with nothing to schedule
(`The helper that installs probes cannot run: ...`), which exercises the same user,
filesystem-view and capability needs as `tasks`; the target's `/tmp` (missing, read-only, or
not searchable by the target's user); and, for a target of another user, the server's
own `CAP_CHOWN`, `CAP_FOWNER` and `CAP_DAC_OVERRIDE` (`tests/unit/test_exchange.py`;
with any one of them dropped from the server's container, probes failed: measured once). A free `sys.monitoring` tool id cannot be seen
from outside: it is checked during the install, and its absence ends the probe as
`Failed`. Measured in `tests/integration` (CPython 3.14 target: available; 3.9 target:
the version reason; a server without `CAP_SYS_PTRACE`: the helper reason, with
`Permission denied`) and in `tests/unit/test_probes_live.py` (both ways of disabling
remote debugging). A build without remote debugging is asked of the target's own
interpreter, started as the helper with `-I` and nothing to inject:
`sys.is_remote_debug_enabled()` there reflects how it was built. A CPython 3.14.10 built
`--without-remote-debug` (measured once, outside CI) was reported with `probes`
unavailable (`Line probes need remote debugging: the target's interpreter was built
without remote debugging (--without-remote-debug).`), its asyncio tasks still readable,
and a `debug_attach` that names the same cause; the helper's exit codes are unit-tested in `tests/unit/test_probes.py`.
`set_probe` decides on the `probes` capability of the session. One stored as unavailable
(by `attach`, say) is checked again first, and the result is stored: a reason that has
passed since does not refuse the probe, and a refusal carries the reason true now, as
`session_status` would report it (`tests/unit/test_probes.py`, the capability refused at
`attach`). One stored as available is not checked again: an install that cannot be made
ends the probe as `Failed`, with its reason, or, when the request could not even be handed
over, is an error result.

Kubernetes, from the Pod Security Standards: the *Baseline* profile
allows `SYS_CHROOT` but not `SYS_PTRACE`; *Restricted* drops every capability. Under
Restricted only `stacks` can work, from a sidecar running as the target's user, and
only where Yama allows it. A sidecar that shares the host's process namespace sees
every process on the node.

## Observe: reading from outside

These read the target's memory. They work on a process that is **completely stuck**,
do not stop it and run nothing in it (`tests/integration`, on a target with a deadlocked
thread).

| Tool | Parameters (default) | Returns / semantics |
|---|---|---|
| `get_stacks` `RO` | `locals` (false), `thread?` (name or `osThreadId`, as a string), `maxFrames` (50; 20 with `locals`), `max` (200), `offset` (0), `sessionId?` | A page of threads `{ osThreadId?, name?, idle?, holdsGil, frames[], framesTruncated? }` plus `readAt`. Each frame is `{ function, file, line, locals?, localsTruncated? }`, innermost first. With `locals`, a frame carries its arguments and local variables, in the reader's order, as `{ name, value, argument? }` under the [value rules](#values-read-from-a-target). `idle` is absent when `osThreadId` is (see [Targets and sessions](#targets-and-sessions-both-profiles)). |
| `list_tasks` `RO` | `max` (500), `offset` (0), `groupBy?` (`"stack"`), `function?` (at most 300 characters), `sessionId?` | A page of asyncio tasks `{ taskId, name?, osThreadId?, coroutineStack[], coroutineStackTruncated?, awaitedBy[], awaitedByTruncated? }` plus `readAt`. `taskId` is a hexadecimal string. `coroutineStack` is the task's own chain of coroutines (`{ function, file, line }`, innermost first, at most 50); `awaitedBy` lists the `taskId` of whatever waits for this one (at most 1000): a task or, from CPython 3.14.11, the future that `gather` creates, which has an entry of its own (named `Future-<taskId>`, with an empty `coroutineStack`) awaited by the task that called `gather`. **Only the tasks of the event loop on the main thread** are listed (see below). The graph can be rebuilt from one page, not across pages; it is not always a tree (cycles are possible: two tasks awaiting each other are each listed as awaited by the other; a waiter that is a bare future with no entry of its own was not seen with `gather` (`tests/integration`), `shield` or `wait_for`, and stays **to verify**: `tests/unit/test_tasks.py`). A target that never imported asyncio has no tasks: the page is empty. With `groupBy` or `function`, see [Grouped view and filter](#grouped-view-and-filter-list_tasks). CPython 3.14+. |

- Because the target is not stopped, a thread that is running can be read mid-change:
  a frame can be missing or stale, and a read can fail and is then retried. On the hung
  targets of the tests the stacks were read consistently; a busy target was not tested.
- `idle` is the reader's own guess that a thread is waiting rather than computing.
- `osThreadId` is the operating system's thread id in both tools, so a task can be
  matched to the thread running its event loop. `get_stacks` returns it on CPython 3.12
  and 3.14 and **not on 3.9**: there, threads can be told apart by name only
  (`tests/integration` checks the stuck thread on 3.9 and the main thread on 3.12 and
  3.14). With the loop blocked, `list_tasks` still answers, and
  `get_stacks` shows the coroutine that blocks it (`tests/integration/test_cpython.py`).
- `taskId` is the task's address: it identifies a task within one read and can be
  reused later by another task.
- **What `awaitedBy` shows.** It points one way: it lists who waits for a task, not what
  the task waits for. A task that waits for a lock, a queue, a socket or a sleep has no
  edge of its own: only its innermost `coroutineStack` frame shows the wait (such as
  `Lock.acquire`), and who holds a lock is not read. A cycle in the graph is two tasks
  awaiting each other's task; a deadlock on locks is not a cycle. Two tasks that each
  hold the lock the other wants were listed with the same three frames (`Lock.acquire`,
  `_ContextManagerMixin.__aenter__`, `holder`), both awaited by the future `gather`
  created and neither by the other: they look like any two tasks waiting for a lock that
  is busy for a good reason (**measured**, CPython 3.14:
  `tests/unit/test_tasks.py`, the two tasks deadlocked on each other's locks).
- `list_tasks` rests on a private module of the standard library, which can change
  between CPython releases; a release it cannot read is reported as `tasks` unavailable.

**What `list_tasks` reads, and how its helper is confined** (`tests/integration`,
`tests/unit`).

- CPython's reader (`_remote_debugging.RemoteUnwinder.get_all_awaited_by()`, 3.14.10 and 3.14.11)
  lists the tasks of the event loop running on the **main thread only**. A loop on
  another thread is not seen, even when the main thread runs one too; `python -m
  asyncio ps` shows the same. An empty list therefore means "no task on the main
  thread's loop", not "no task". The integration test fails when a CPython release
  lifts this, so that this text can be revised.
- Entering the filesystem view of a process of another user (`/proc/<pid>/root`) needs
  `CAP_SYS_PTRACE`, like reading its memory: a root server without it gets
  `Permission denied`.
- `taskId` is a string: an address does not always fit the integers a JSON client
  keeps exactly.
- The helper runs the target's interpreter with `-I -S`: besides ignoring the
  environment and the user's site directory, it does not process the target's
  `site-packages` (whose `.pth` files would run code). Only the standard library is
  needed. The server's own interpreter, run by the launcher's `--reader` mode, imports
  the modules the code needs before the switch, and nothing after it.
- In `--reader` mode the launcher holds `CAP_SYS_PTRACE` in its permitted, effective and
  bounding sets and no other capability, as the target's user, with privilege gain on exec
  forbidden and no process or thread of its own (`tests/unit/test_peer_switch.py`). It
  reads the target's memory and the files of the target's interpreter, as py-spy does in
  the server: a flaw in CPython's reader exploited by a hostile target would give that
  capability, in the server's PID namespace.
- The server's launcher (`pyvoyant.peer`) names the target by a descriptor of its `/proc` directory, so a pid reused by another process is never
  entered; forbids privilege gain on exec before anything else; imports nothing and
  runs no Python signal handler once inside the target's filesystem view (CPython
  3.13+ imports `traceback` to print an exception, which would load the target's
  file); and discards the interpreter's stderr. **No error message carries text
  written by the target's interpreter.**
- The helper is still confined like the **server**, not like the target: it keeps
  the server container's seccomp filter, AppArmor or SELinux label, cgroup and
  resource limits. A server confined more loosely than the target lets the target's
  interpreter do what the target itself cannot; run the server at least as confined
  as its targets. The helper can start no process or thread, except for a root target
  (see below).
- A result is cut at a whole item to stay within 256 KiB; a single item larger than
  that is refused with what to narrow, not returned.
- The following hold, most of them with a test (`tests/unit/test_peer.py`,
  `tests/unit/test_peer_switch.py`, `tests/unit/test_tasks.py`): a target in another user
  namespace is refused (its capabilities would otherwise be granted in the server's namespace); the target's
  program name does not appear in an error; after the switch only modules built into the interpreter can be
  imported; children the helper leaves behind are killed even after it exits; the
  reader's output is bounded to 4 MiB and 20 000 tasks and parsed off the server's
  event loop; ids, lines and paths are bounded so that one task stays under the
  result limit; `attach` and `session_status` read only the number of tasks.
- A helper for a root target needs that target's capabilities: the kernel refuses a
  read of a same-user process that holds capabilities the reader lacks (a helper with
  none fails). So the helper of a root target holds `CAP_SYS_CHROOT` when the target
  does.

**What the helper can reach** (measured once, in the integration setup: the server and
each target in separate containers that share a PID namespace, with the interpreter
running test code in place of the reader, for a non-root target and for a root one;
`tests/integration` checks only the helper's user, capabilities and `NoNewPrivs`):

- It inherits no descriptor from the server. The server's filesystem view, working
  directory, environment and open files are refused to both; a root target's helper
  can list the numbers of the server's descriptors, nothing more.
- The classic escape (`chroot` into a subdirectory, then `..`), tried from a root
  target's helper, stays in the target's filesystem: a file present only in the server's
  container is not visible. Other escape routes were not tried.
- It runs in the server's network, IPC, UTS and mount namespaces, not the target's.
  For as long as a read may take (15 seconds, and up to three attempts), the target's
  interpreter can use the server's network. In a Kubernetes pod the containers share the network namespace
  anyway; between containers that do not, this is a reach the target lacks.
- The helper can start no process or thread: `RLIMIT_NPROC` is lowered to 1 after the
  user switch, and the fork is refused. Without that, a child the interpreter detached
  into a new session would outlive the helper, in the server's cgroup, and keep the
  call waiting for its full timeout. **The kernel does not apply that limit to root**,
  nor to a holder of `CAP_SYS_RESOURCE` or `CAP_SYS_ADMIN`: a root target's helper can
  still leave a process running in the server's cgroup and namespaces. Reading the tasks of a root target trusts
  that target as much as the server's container.
- Not tried, reasoned only: escapes that need `CAP_SYS_ADMIN` (mounts) or
  `CAP_DAC_READ_SEARCH` (`open_by_handle_at`). Neither is in Docker's default set, and
  the helper holds them only if its target does, in which case the target can leave its
  own container without the helper.

### Grouped view and filter (`list_tasks`)

A service at the moment it is diagnosed often has hundreds of tasks, most of them alike.
`list_tasks` asks the same question at another grain; without `groupBy` and `function`
its result is unchanged.

- `function` keeps the tasks with a frame of that function in their `coroutineStack`:
  its name as listed (`Lock.acquire`) or the last part of it (`acquire`).
- `groupBy: "stack"` returns one item per distinct `coroutineStack`:
  `{ count, coroutineStack[], coroutineStackTruncated?, samples[] }`, where `samples` is
  at most 5 `{ taskId, name? }`, the lowest task ids of the group. The key is the frames
  only (`function`, `file`, `line` of each) and whether the stack was cut, never
  `taskId`, `name`, `osThreadId` or `awaitedBy`, which differ per task. Tasks that differ
  only beyond the 50th frame fall in one group, marked `coroutineStackTruncated`.
- **Aggregated before paging.** The server holds the whole read before it pages: it
  filters, then groups, then orders, then pages, then cuts at the result limit. A count
  is therefore exact for its read, whatever the page shows. With `groupBy`, `max` and
  `offset` count groups and the 256 KiB cut falls on a whole group; with `function` alone
  they count matching tasks.
- **Coverage is stated.** `tasksRead` (the tasks of the read), `tasksMatched` (with
  `function`), `total` (the groups, or the matching tasks) and, with `groupBy`,
  `tasksInPage` (the tasks the returned groups cover). A page that does not hold every
  group has `truncated` and `nextOffset`, and `tasksInPage` lower than what was read or
  matched: what is shown is not the whole distribution. The next page is a new read.
- **Order.** Largest group first; ties by the stack itself, frame by frame, never by the
  order the reader returned (`tests/unit/test_tasks.py`). A rare group, often the one
  that matters, is the first to be cut: `function` reaches it, and the coverage fields
  show that something was cut.
- **The same stack is not the same wait.** Tasks of one group can wait for different
  resources: the two tasks deadlocked on each other's locks above fall in one group.
- **No identity across reads.** A sample `taskId` is a `taskId`: valid within its read.
  A group has no id. The counts of one stack in two reads can be compared as counts;
  nothing says they are the same tasks.
- With `function`, an `awaitedBy` can name a task the filter left out, as it can name
  one on another page.
- Grouping shrinks what the client receives, not what is read: the reader still reads
  every task.

Measured through the server (CPython 3.14.11 server and target, Linux in Docker on
x86-64, three reads each, all equal) on the service program of
`tests/unit/test_tasks.py`: requests waiting on one queue through nine coroutines, two
tasks deadlocked on each other's locks, a task awaiting a bare future, a sleeper, the
main task and the future `gather` creates. With 300 requests (306 tasks) the ungrouped
result was 241,801 bytes in one page, and the grouped one 2,184 bytes: 6 groups of 300,
2, 1, 1, 1 and 1. With 2000 requests (2006 tasks) the ungrouped page held 327 tasks in
261,275 bytes and was truncated, and the grouped result was 2,199 bytes, the same 6
groups with 2000 first. The test reads that program live with 300 and 2000 requests and
checks the six groups (five before CPython 3.14.11, where the future `gather` creates
has no entry of its own: seen on 3.14.10 in CI on Windows).

## Observe: line probes

A probe captures the local variables and the call stack **just before a chosen line
executes**, the next time it does, without suspending any thread, and keeps doing so at
a bounded rate. Values assigned by that line are not yet visible.

| Tool | Parameters (default) | Returns / semantics |
|---|---|---|
| `set_probe` | `file` (at most 4096 characters), `content?` (at most 10,000), `line?`, `maxCaptures` (20; at most 1000), `intervalMs` (1000; at least 100), `ttlMs` (300000; at most 3600000), `timeoutMs` (10000), `sessionId?` | `ProbeInfo`. |
| `list_probes` `RO` | `max` (200), `offset` (0), `sessionId?` | A page of `ProbeInfo`, including probes that have ended. A page is also cut at a whole probe to stay under 256 KiB, since one `ProbeInfo` can reach tens of kilobytes through `functions`. |
| `get_captures` `RO` | `probeId?` (omitted: every probe of the session), `afterSeq` (0), `max` (20), `timeoutMs` (0), `sessionId?` | `{ items[], nextSeq, dropped, ended }`: captures with `seq` greater than `afterSeq`, oldest first. `seq` counts across the whole session. With none available and `timeoutMs` (at most 600000) greater than 0, blocks until the first one, the end of every probe the request covers, or the timeout; it returns at once when `dropped` is not 0. Pass `nextSeq` as the next `afterSeq`. `dropped` counts captures matching the request that were taken after `afterSeq` and are no longer held. `ended` is true when every probe the request covers has ended and nothing more will arrive: stop asking. |
| `remove_probe` `I` | `probeId`, `sessionId?` | `ProbeInfo`. Captures already taken stay readable until the session is closed. |

**Choosing the line.** `file` is matched only against the source paths of code the
target has loaded: either the full path as the target sees it, or a suffix made of whole
path components (`orders/api.py` matches `/srv/orders/api.py`, not `/srv/reorders/api.py`).
No other file is ever opened. Prefer `content` (the source text of the line): the line
is found by matching it in the target's own copy of that file, whole and without the blanks
around it, and `line` (1-based) then only picks the nearest of several matches. Without
`content`, `line` is required.

All of this is decided **inside the target, during the install**, not by the server.
The server cannot tell which file a suffix such as `orders/api.py` names without asking
the target what it has loaded, and a server reading the target's files as root through
`/proc/<pid>/root` would resolve absolute links found there against its own root (from
the kernel's path rules; not measured here). So a file that is not loaded, or a line
no loaded function contains, ends the probe as `Failed` with the candidates in `error`
(the loaded files of that name, or the lines with code nearby), rather than returning an
error result. With `content`, so do a source file the target cannot read or one larger
than 16 MiB, no matching line, and several matching lines that `line` does not settle
(the matching lines are listed); without `content` the source file is not read at all.
Each such attempt counts against the install rate. The server opens no file of the target, and the target opens only the
loaded file the request names.

A line that is listed for a function but never produces an event is refused the same
way: the line of a `def` (`starts a function (its def)`), even though the module or
an enclosing function does produce an event there once, when it defines the function
(`tests/unit/test_agent.py`, `tests/integration`); and, on CPython 3.14, a function
whose whole body is on its `def` line, which produces no line event of its own (on 3.12
it does; measured once). Code that has no source file in the target cannot
be probed. The file on disk is trusted to be what the process loaded: after a
deployment that replaced files under a running process, `content` can point at the
wrong line. Until the install, `ProbeInfo.file` is the `file` that was asked for; after
it, the full path as the target sees it.

**`ProbeInfo`** is `{ probeId, file, line?, functions[], state, captured, maxCaptures,
expiresAt, installMs?, endReason?, error? }`. `line` is absent while a probe chosen by
`content` is `Pending`: the target has not matched it yet.

### Probe lifecycle

| `state` | Meaning |
|---|---|
| `Pending` | Requested, not yet installed. Installing happens on the target's **main thread** the next time it executes Python code, never while that thread is blocked in a long call (`tests/unit/test_probes_live.py`). So under an asyncio server it waits for the event loop's next turn: uvicorn's loop turned on its own, with or without traffic (a periodic tick of its own, inferred), while an idle asyncio server with no timers ran the script only at its next event (measured once, CPython 3.14.10). `set_probe` returns `Pending` when `timeoutMs` passes first. `remove_probe` on a `Pending` probe withdraws it: what is injected is always the same small loader, which installs whatever requests it finds when it finally runs, so a withdrawn request is simply no longer there. |
| `Armed` | Installed and capturing. |
| `Removing` | Removal requested and not yet confirmed by the agent within 2 s (see below): the probe may still capture until its own limits end it. |
| `Ended` | No longer capturing. `endReason` is `MaxCaptures`, `Expired`, `Removed`, `TargetExited` or `Failed` (with `error`). It stops capturing at that moment, from a thread of the probe agent (see below); what it shares with other probes of the target (a monitored line or function, the `sys.monitoring` tool id, the agent's thread) is released when the last of them no longer needs it. |

- `expiresAt` is fixed when `set_probe` is called. A probe that is still `Pending` at
  that time is never installed.
- A probe whose code is replaced while it is armed (a reloaded module, code built at
  run time) goes silent and still shows `Armed` until it expires: a **design** limit.
- If the target exits, its probes become `Ended` with `TargetExited`; their captures
  stay readable.

**What no capture shows.** An empty result of `get_captures` establishes only that no
matching capture was returned. That the line did not run is a stronger conclusion: it
needs a known window of observation and the guarantees that apply in it, each described
above: whether and when the probe was active (`Pending` is not installed; `Armed`; ended,
with `endReason`), sampling (at most one capture per `intervalMs`, up to `maxCaptures`),
loss (`dropped`, and the most recent 1000 captures kept per session), the process
observed (one worker per session), and whether the probed code is still the code that
runs (replaced code goes silent while the probe shows `Armed`). The moment a probe
became `Armed` is **not reported**: `expiresAt` bounds the window at its end, and
nothing in a result bounds it at its start.

**Removal and release.** Removal and expiry are carried
out by a thread of the probe agent (the code the loader runs inside the target,
[src/pyvoyant/agent.py](../src/pyvoyant/agent.py)), not by the main thread: switching a
function's events off, unregistering the callback and freeing the tool id all work
from that thread (CPython 3.14, `tests/unit/test_agent.py`, `tests/integration`). So
`remove_probe` does not need the main thread to end an `Armed` probe, also while that
thread is blocked in a long call (`tests/unit/test_probes_live.py`), and returns
`Removing` only when the agent's thread has not answered within 2 s
(for example while another thread keeps the GIL). A request the agent has not taken
yet is withdrawn by the server itself, as for `Pending` above. After `close_session`
with a probe that could not be removed, the session's directory stays until that
probe ends, and the agent then deletes it.

### Safety limits

Enforced inside the target, so that they hold when the server has gone away or a
second server is attached:

- **Cost between captures.** After a capture the probed line is switched off and
  switched back on once per `intervalMs`, so the probe is called once per capture and
  not once per pass, and a hot loop's throughput stays within its own variation (see
  the measurements below). Re-arming never uses the process-wide restart, so other
  monitoring tools (coverage, a debugger) are not re-armed with it. It does re-arm
  **every line of the function the probe is in** (`tests/integration/test_cpython.py`): each of those lines then costs one
  call before it switches itself off again, and two probes in one function are both
  re-armed at the shorter of their intervals, the slower one declining to capture until
  its own interval has passed. The cost of this re-arming is measured below.
- **Self-ending.** Every probe stops capturing on its own at `expiresAt` or
  `maxCaptures`, by the clock, whatever the server or a debugger is doing.
- **One request at a time.** Injections into one process are serialized by the server
  and requests are queued, because a second injection replaces one that has not run yet
  (`tests/integration/test_cpython.py`). Two servers on one target cannot coordinate this: a second
  server on the same target is **unsupported**.
- **Install rate.** At most 8 probes at a time and 10 install attempts per minute per
  target, counted in the target; an attempt that fails counts. `installMs` reports how
  long the install kept the main thread. One install is not interruptible: on a very
  large heap it can take longer than the figure measured.
- **Exact limits under concurrency.** Several threads can reach a probed line before
  it switches off, and generators, coroutines and recursive calls share one function:
  the probe counts and decides under a lock, so `maxCaptures` and `intervalMs` hold
  whatever runs at once (three probes in a target running four busy threads each kept
  their own limits: `tests/unit/test_probes_live.py`).
- **Not inherited.** A process forked from the target starts with the probe cleared:
  a child would otherwise keep the callback without the threads that end it. In a real
  target the child released the tool id and the parent kept capturing
  (`tests/unit/test_probes_live.py`; the agent alone in `tests/unit/test_agent.py`).
- **No expressions.** A probe carries no condition and no expression: either would be
  caller code running in the target. Everything the caller supplies reaches the target
  as data, never as part of code.
- **Failures stay inside.** An error in the probe ends it with `Failed`; it is not
  raised in the target's code. An interrupt or exit request that arrives during a
  capture is passed on untouched.

All probes of a target share one `sys.monitoring` tool id. In the workers of real
servers (`tests/unit/test_frameworks_live.py`, gunicorn and Celery as locked in
`requirements-dev.txt`), a probe is installed on the worker's next piece of work, because
an idle worker waits in a blocking call:

- a gunicorn sync worker: `Pending` until its next request (or its own periodic
  wake-up), then it captures that worker's requests only; the request that runs the
  loader may pass the line before the install. When gunicorn replaces its workers
  (`SIGHUP`), the probe ends `TargetExited` and the session `Exited`;
- a Celery prefork pool process: `Pending` until a task reaches it, then it captures.

A probe is set in one worker process: the other workers of the same server need their own
sessions.

**Cost and limits, measured** with [scripts/probe_overhead.py](../scripts/probe_overhead.py)
(CPython 3.14.10, Docker Desktop on x86-64, one run each).

- *Cost between captures.* On a line inside a hot loop that ran 25–27 million times in
  2 s, the probe was called 16–18 times at `intervalMs` 100 and twice at 1000, once per
  capture; the loop's throughput stayed within the variation of the windows without a
  probe (median −0.6% and +1.2%, windows varying by about 3%). Re-arming costs the
  function's next call one callback per line: about 2 µs for a function of 10 lines,
  15 µs for 100, 155 µs for 1000, once per interval. At `intervalMs` 100 a probe
  captured 16–18 times in 2 s rather than 20: the function is re-armed on the agent
  thread's next turn after the interval, so `intervalMs` is the shortest gap between
  captures, not a rate.
- *One capture* under the value rules took a median of 24–27 µs (99th percentile
  43–92 µs) for a frame holding an object, a dict and a list.
- *Install.* `installMs` grows with the objects the install scans for the probed code:
  2–3 ms among 11 000 objects tracked by the garbage collector, 46–55 ms among 1
  million, 124–148 ms among 3 million; 12–23 ms for the integration target.
- *Exact limits under concurrency.* A thread that reaches the probed line while another
  is deciding skips that capture instead of waiting (unit-tested). A thread that takes a
  capture can wait briefly for the probe's own lock while it records it.
- *Not inherited* is also tested in the test process on CPython 3.12+ (a child forked
  with a probe armed has no tool id, probe or callback left).
- Code that runs inside a `sys.monitoring` callback produces no event for any other tool
  (measured on 3.12 and 3.14): a debugger, profiler or coverage run in the target does
  not see the probe's own code.

Two effects on the target are outside the probe's control and are stated rather than
promised away. Taking a capture asks the interpreter for the current frame, which runs
the target's audit hooks, if it has any, on the probed thread: a hook that blocks,
blocks that thread. And scheduling a script in the target rewrites a word of the
interpreter's state that signal delivery also uses; from CPython's source, a signal
arriving at that exact moment could be handled late (**to verify**; not observed).

### Files in the target

A probe needs a directory in the target's filesystem, where requests are queued and
captures are written. The directory has a random name per session, is created without
following links, belongs to the target's user (so that a target running as another user
than the server can read its requests) with owner-only access (so that no other user
can), and is deleted when the session is
closed, but never while an injection is still waiting to run: a scheduled script whose
file has gone makes the target print a traceback on its own stderr (measured once). The
server collects captures continuously, not when a tool asks, and keeps the
most recent 1000 per session; what waits in the target is capped at 4 MiB, beyond which
the probe drops captures and counts them. If the server disappears, captures written
since stay in that directory until the target's filesystem is cleaned.

The directory belongs to the target's user, so anything running as that user can alter
what is in it, including the loader. That is not an escalation, since such a process
can already change what the target executes, but it means the server treats everything
it reads back from that directory as untrusted: it opens files there without following
links and without blocking, accepts only regular files of bounded size, and takes
their content as claims made by the target, not as facts.

**`Capture`** is `{ seq, probeId, time, osThreadId, threadName, function, file, line,
locals, stack[] }`. `locals` follows the [value rules](#values-read-from-a-target);
`stack` is at most 20 frames of `{ function, file, line }`, innermost first. The cost of
one capture is measured under [Safety limits](#safety-limits).

**Captures and files** (tested in `tests/unit`).

- A probe also cuts a rendered value at 1000 characters as a whole (a container of cut
  strings can otherwise reach tens of kilobytes), and the server keeps one capture under
  64 KiB: values are cut to 200 characters, then variables are dropped from the end.
  A cut value is marked like any other cut; dropped variables, like a frame of more
  than 50, set `localsTruncated: true`, as in `get_stacks`.
- `threadName` is absent for a thread that was not started through `threading`.
- `get_captures` cuts its page at a whole capture to stay under 256 KiB: `nextSeq` is
  then the last capture returned and `ended` is false, so the next call continues
  there; there is no `truncated` field. `timeoutMs` accepts 0 to 600000, for
  `set_probe` and `get_captures` alike.
- The agent's version is a hash of the agent file the server copies. An agent that
  another release of the server loaded stays in a target until it exits, and refuses
  this server's requests: the probe ends `Failed` (`another release of PyVoyant loaded
  its probe agent in this target; ...`) rather than having its request read by code
  that may understand it differently (`tests/unit/test_probes.py`, with the agent's
  version set by the test; seen once on a target that outlived a rebuild of the
  server).

**What the target can claim, and the server's own limits** (tested in `tests/unit`).

- Every count the target writes back is clamped to what the server knows is possible:
  `captured` to `maxCaptures`, the captures written to `captured`, those dropped in the
  target to what was captured and not written. The server reads at most `maxCaptures`
  capture rows per probe over its lifetime; rows beyond that, and capture files of a
  probe that has no room left, are deleted unread. One pass over the directory lists at
  most 4096 entries and reads at most 8 MiB of capture files, off the server's event
  loop.
- `dropped` in `get_captures` is kept as at most 256 ranges of `seq` per probe. Past
  that, the oldest ranges are merged: a call whose `afterSeq` falls inside a merged
  range can count up to that range's own count, which includes drops before `afterSeq`.
  Totals stay exact.
- A probe that has not ended 10 s after its `expiresAt` is ended by the server, as
  `Expired` (or `Removed` if its removal was asked for): the agent stops every probe at
  `expiresAt` by itself, so its final status was lost or never written. The same
  applies to `Pending` and `Removing`, so `ended` always becomes true in the end.
- The agent answers every request it takes, so the server never waits for an install
  that cannot come. A request that is not a regular file, is larger than 256 KiB, is not
  JSON, or names another probe than its file name ends the probe as `Failed` (`the
  request could not be read`, `the request is larger than 256 KiB`, `the request is not
  one this server wrote`). The server refuses with an error result, before writing
  anything, a request that would be larger than 256 KiB once encoded; only a very long
  redaction list makes one that large.
- An injection is over once the agent has taken a request written before its loader
  ran, even if what the agent writes back about its run is lost, so one lost write does
  not block every later injection. Requests the server withdrew do not count: the
  loader may still run. While a scheduled loader has not been seen to run, the server
  schedules it again after 5 s, then after twice as long each time, up to 60 s, whether
  or not requests are waiting; scheduling it again replaces one still waiting, so at
  most one loader waits at a time, but a loader that ran without its report being seen
  is run again. Only a request seen taken or a run seen reported ends the doubt
  (`tests/unit/test_probes.py`).
  On a target whose main thread stays blocked, this costs a start of the helper at about
  5, 15, 35 and 75 s, then one a minute.
- If the session's directory is deleted or replaced, every probe of the session ends:
  `Removed` if its removal was asked for, otherwise `Failed` (`the probe's directory in
  the target was deleted`); captures not yet collected are counted in `dropped`. The
  next `set_probe` makes a new directory. `close_session` then says `closed`.
- A failure of the server's own pass over the directory is logged once per run of
  failures, and the passes back off up to 5 s apart instead of repeating every 0.1 s.
- In the agent: a source file that is not a regular file (a pipe, a terminal, a
  device) is refused without being opened for a blocking read; rendering a value
  never hashes, compares or tests the truth of its type or of a key of its class's
  namespace, so a metaclass or a `str` subclass defining `__hash__` or `__eq__` runs no
  code during a capture; and a process forked while another thread held the agent's
  lock can still install probes (unit-tested on CPython 3.12+).

## Debug profile

Present only when the server starts with the `debug` profile. Built on debugpy. It is a
**local tool**: the server has to share the target's filesystem (see the limits of
`debug_attach`). "Measured" in this section means run with debugpy 1.8.22 on Linux in
`python:3.11` to `python:3.14` slim containers (x86-64, Docker Desktop), through the
server's own tools (`tests/unit/test_debug_*.py`, `tests/integration/test_debug.py`);
what is still **to verify** is marked where it applies.

- debugpy is not a dependency of the `observe` install: it is the `debug` extra
  (`pyvoyant[debug]`, or `requirements-debug.txt`), and the server refuses to start the
  `debug` profile without it. The `observe` profile never imports it.
- debugpy 1.8.22 declares `Requires-Python: >=3.10`, and it runs inside the target. So
  **every target of this profile needs CPython 3.10 or later**: a launch is refused when
  the chosen interpreter does not answer a version of 3.10 or later (debugpy itself would
  wait about a minute and then report only a timeout), and an attach to an older process
  is refused up front.
- debugpy's adapter runs as a child process of the server and speaks the debug adapter
  protocol over pipes. Its listener for debugger clients, which takes connections
  without authentication and cannot be made to require any (from debugpy's source), is
  switched off for sessions started while `set_auto_attach` is off. The listener the target connects back to remains, on loopback, guarded by a
  random token that debugpy puts on the command line of the debugged process and of its
  injector, where local users can read it (from debugpy's source: `servers.py`,
  `launcher/handlers.py`). For a launch the adapter also listens for debugpy's launcher and
  takes the first connection (from its source, `launchers.py`). So the loopback
  interface of the server's network namespace is not a boundary: see `SECURITY.md`.

### Lifecycle

| Tool | Parameters (default) | Returns / semantics |
|---|---|---|
| `debug_launch` | `program` (path to a `.py`) or `module` (as for `python -m`), `args?`, `cwd?` (the program's folder, or the server's for a module), `env?`, `python?` (the interpreter to run; default: `python3` on the server's `PATH`), `stopAtEntry` (false) | `SessionInfo` with `mode: "Debug"`. A failed launch leaves no session behind. |
| `debug_attach` | `pid`, `timeoutMs` (10000) | `SessionInfo`. Attaches the debugger to a running process, creating its session or turning its `Observe` session into a `Debug` one; probes already armed keep working. The process keeps running if the debugger is later detached. See the limits below. |
| `debug_test` | `target` (a pytest node id or path), `args?`, `cwd?`, `python?`, `timeoutMs` (120000) | `SessionInfo` of the test run, started under the debugger. `python` must have pytest installed. Fails at once, with the end of the output, if the run exits before the debugger is attached; not reaching the first line within `timeoutMs` is an error too, and leaves no session. Parallel test runs are not supported. |
| `restart_debugging` `D` | `sessionId?` | `SessionInfo`. Ends the process and launches it again with the same program, arguments and `env`; keeps the session id and breakpoints, with a new `pid` and `startedAt`. Probes of the old process end as `TargetExited`; their captures stay readable. Done by the server: debugpy offers no restart. Launched sessions only. If the relaunch fails the session is left `Exited`. |
| `set_auto_attach` `I` | `enabled` | Child processes of a **launched** process become sessions of their own. Off by default. Turning it on is refused, with the reason, unless the server was started with `--allow-auto-attach` (an option the `observe` profile refuses): it opens debugpy's unauthenticated listener, and what widens exposure is chosen when the server starts ([ADR-0001](adr/0001-one-server-profile-gated-capabilities.md)). Turning it off always works. Returns `"on"` or `"off"`. For a process reached with `debug_attach`, debugpy does not report children: they run without a debugger (see the limits below). |
| `get_output` `RO` | `maxChars` (10000), `sessionId?` | `{ text, truncated, state, exitCode? }`: the most recent stdout/stderr of a launched process, from a bounded buffer of 64 KiB. |

Limits of `debug_attach`:

- **The target must be able to open the debugger's files and call the server back.**
  From another container the attach gave no answer at all, and so did a root server
  attaching to a target of another user in the *same* container; each attempt made the
  target print a traceback on its own stderr (measured once, CPython 3.14.10). Because a failed attempt is
  not free of effects, the server does not try when in doubt: it refuses, with an error
  result, unless the target has the server's own user, filesystem view and network
  namespace (each rule in `tests/unit/test_debug_access.py`; another user and another
  container in `tests/integration/test_debug.py`). That is stricter than necessary on
  purpose; `capabilities.debugger` says so beforehand.
- **A timeout is not a cancellation.** With the target's main thread blocked the attach
  gives no answer, then succeeds by itself when the thread wakes. When `timeoutMs`
  passes the tool returns the session with `debuggerPending: true`. From there the
  session either becomes a `Debug` session, or, once the debugger's own wait is over,
  goes back to `Observe` with a message that the debugger's script may still run in
  the target later and find nobody to talk to. Measured: the script ran when the main
  thread woke, could not connect, and printed its traceback on the target's own stderr
  (`Error executing debugger script`, `ConnectionRefusedError`); the process ran on and
  could be attached again (`tests/unit/test_debug_profile.py`).
- On 3.14 it takes about a second and needs no other program. The interpreter
  doing the attach has to be the same Python minor version as the target (CPython's
  documented rule for injected scripts); the server always meets it (see below).
- On older versions, or when the first attempt fails with an error, debugpy uses `gdb`,
  which **stops the target** while it injects: on CPython 3.12 with gdb 16.3
  the target was held 0.48–0.59 s in six runs, and the attach took about one second
  (`tests/unit/test_debug_profile.py`, which checks only that it was held; CI installs gdb
  for 3.12 only). `lldb` alone does
  not count: debugpy 1.8.22 turns to it only when `PYDEVD_ATTACH_PREFER_LLDB` is set, and
  in the one attempt made that way, on 3.12, the attach never completed and the target
  died.
- **Children of an attached process run, without a debugger.** Left alone, debugpy makes
  every Python child the process starts (`subprocess`, `multiprocessing`'s spawn,
  `os.fork`) wait for a debugger that nobody sends, and goes on doing so after the
  detach. The server switches that off in the target as soon as the debugger is loaded
  there, for as long as the process lives (`tests/unit/test_debug_profile.py`,
  `tests/unit/test_windows_live.py`). A child started in the instant between the two, or
  by a process whose attach failed in between, still waits; attaching again repairs the
  process for the children that follow (measured once). A breakpoint does not stop a
  forked child.
- debugpy stays loaded in the process after `close_session` (its compiled modules stay
  mapped), with none of its threads left running; the process can be attached again
  (`tests/unit/test_debug_profile.py`).

**Launch.**

- A launched process is always held before its first line until its session exists,
  then let go unless `stopAtEntry` is true; so no event of the program is lost before
  the session can be addressed. `debug_test` always returns its session stopped at
  entry (set breakpoints, then `continue`), and runs pytest with `-p no:xdist`.
- `python` is a path (a relative one is taken from `cwd`) or a name looked up on the
  server's `PATH`; the default is `python3` on `PATH`, not a `python3` inside `cwd`.
  Before launching, the server asks the interpreter for its version (10 s at most): a
  program that is not CPython 3.10 or later fails at once with what it answered. Without
  that check, debugpy given `/bin/true` as the interpreter waits 30 s and fails with no
  cause, and `/bin/false` for `debug_test` waits 60 s.
- A launched program gets the server's environment plus `env`, and runs with
  `justMyCode` off: stepping and exception stops also go into the standard library.
- `get_output` keeps the last 65,536 characters of a launched process's output. For an
  attached one the server does not ask debugpy to copy the output, so it goes where it always went, and debugpy's
  default copies none of it: `get_output` stayed empty while the attached process
  printed (`tests/unit/test_debug_profile.py`).
- `close_session(terminate=false)` on a launched session is refused: debugpy ends a
  process it launched when the debugger leaves, whatever it is asked.
- `restart_debugging` reports the session `Starting` while the new process starts. A
  relaunch that fails (the program file deleted meanwhile) leaves it `Exited`, with
  debugpy's message (`No such file or directory`).
- `set_auto_attach` applies to launches made after it (`debug_launch`, `debug_test`,
  `restart_debugging`), not to processes already running. With it on, each child of a
  launched program became a session of its own, in mode `Debug`. A session started
  while it was on keeps its adapter's client listener open until it is closed or
  restarted with it off (measured: two listening ports, still two after turning it off,
  one after the restart). A reported child becomes a session only if its parent chain
  leads to the launched process; otherwise the server does not even connect to it.

**What ends a debugger.** Whatever ends a call or a
session, the server leaves no adapter and no launched program behind, and no call waits
on a session that is gone:

- A `debug_launch`, `debug_attach`, `debug_test` or `restart_debugging` that the client
  cancels (its request timeout) closes what it had started: no adapter and no program
  remain, a launch leaves no session, an attach leaves an `Observe` session that can be
  attached again, and a restart leaves the session `Exited`.
- `close_session` or `restart_debugging` ends every `continue` or step still waiting on
  that session at once, with an error saying the session was closed or restarted.
- A request the debugger does not answer within 30 s (an `evaluate` that never returns,
  say) is a fault: the server closes the adapter and the session becomes `Faulted`,
  with a message, and `debug_attach` returns that same session until `close_session` ends
  it. A launched process ends with its adapter; an attached one keeps running. Without
  this, a 40 MB `evaluate` result would leave the session `Stopped`
  with every later request timing out.
- When an attached target's adapter dies while the target is stopped, the target runs
  again, and the session becomes `Faulted` with a message
  (`tests/unit/test_debug_profile.py`; on Windows `tests/unit/test_windows_live.py`).
- When the server dies (SIGTERM or SIGKILL), its adapters die with it (the kernel's
  parent-death signal, or, where the adapter's interpreter cannot set it, a thread that
  watches the parent) and launched programs end with their adapter.

**Attach.**

- The adapter that injects the debugger is run with **the target's own interpreter**
  (its `/proc/<pid>/exe`), so the "same Python minor version" rule above always holds.
  That interpreter must be a `python` binary.
- On CPython 3.14 `debug_attach` returns `Running` in about one second, with nothing
  but the target's interpreter; detaching (`close_session`) leaves the process running.
  Where Yama does not restrict tracing, it works the same from a root server container
  without `CAP_SYS_PTRACE`, on a target of the same user in that container
  (`tests/integration`). debugpy prints its
  frozen-modules warning on the attached target's own stderr.
- A target started with `PYTHON_DISABLE_REMOTE_DEBUG=1` fails in about one second:
  debugpy's injector prints that remote debugging is not enabled and then tries `gdb`.
  The tool returns that cause as an error; the session stays `Observe` and the process
  keeps running.
- Before 3.14 the server refuses `debug_attach` up front when `gdb` is not installed,
  instead of letting debugpy try; with `gdb` installed it attaches (see
  the limits above).
- A target whose main thread is asleep: the tool returns `debuggerPending: true` after
  `timeoutMs`, and the session becomes `Debug` by itself when the thread wakes. When the
  target never runs Python again, the session goes back to `Observe` with a message
  once debugpy's own wait (60 s, set by the server) is over. The injected script may
  run later, and complain in the target (see the limits above). Closing the session
  while the attach is pending leaves the process running.
- If the adapter process dies, the session becomes `Faulted` with a message, and the
  target keeps running.

### Breakpoints

| Tool | Parameters (default) | Returns / semantics |
|---|---|---|
| `set_breakpoint` | `file`, `content?`, `line?`, `condition?`, `hitCondition?`, `logMessage?`, `sessionId?` | `{ id, verified, file, line }`. The server reads `file`, a path on disk (see below), and picks the line: with `content`, the lines equal to it (ignoring surrounding blanks), or else the lines containing it, `line` then choosing the nearest; without it, `line` (the file is read in this case too). The code need not be loaded yet. |
| `set_function_breakpoint` | `functionName` (a bare name), `condition?`, `hitCondition?`, `sessionId?` | `{ id, functionName }`. Stops in every function with that name. There is no `verified`: debugpy reports every name as verified, including one that exists nowhere, so a mistyped name is only noticed by never stopping. |
| `set_exception_breakpoints` `I` | `filters` (`raised`, `uncaught`, `userUnhandled`), `sessionId?` | `"ok"`. An empty list disables them. |
| `list_breakpoints` `RO` | `sessionId?` | Array of source and function breakpoints. |
| `remove_breakpoint` `I` | `id`, `sessionId?` | `true` if it existed. |
| `clear_all_breakpoints` `I` | `sessionId?` | `"cleared N breakpoint(s)"`. |

Breakpoint ids are assigned by the server, shared by both kinds, and stable across
`restart_debugging`.

**Breakpoints, measured.**

- `file` is a path on disk: absolute, or relative to the target's working directory
  (the launch's `cwd`, or the attached process's own). It is **not** matched as a
  suffix of whole path components, as `set_probe`'s is: the debugger needs the real
  path, and in this profile the server shares the target's filesystem.
- debugpy reported every source breakpoint `verified` at once, with no wait for the
  code to load, including one on line 1 and one in a file that is not Python
  (`/etc/hostname`). A breakpoint on a blank line came back moved to a line with code:
  the returned `line` is debugpy's, so compare it with the one asked for. `verified`
  therefore says little; a stop says more.
- `condition` and `hitCondition` stopped as asked (`order.number == 3`; `2`). A
  condition that cannot run (`this is not python`) is accepted and **never stops**,
  with no error. A `logMessage` does not stop; its text arrives in `get_output` with
  the program's output, not always in order with it.
- With `justMyCode` off, `raised` stops at every exception raised and caught anywhere,
  the standard library included: over a hundred stops in the `re` module before the
  program's own exception. Turn it on close to the code in question. `uncaught` stopped
  on the line that raised the exception that ended the program (exit code 1).
- Breakpoints, function breakpoints and exception filters can be changed while the
  process runs or after it exited; `restart_debugging` sends them all to the new
  process.

### Execution

| Tool | Parameters (default) | Returns / semantics |
|---|---|---|
| `continue` | `timeoutMs` (30000), `sessionId?` | `StopOutcome`: `{ state, stop?, exitCode?, message? }`. Refused unless the target is stopped. Resumes **every** thread (measured). debugpy 1.8.22 resumes one thread alone only when the client asks with `singleThread` and has turned off its default of stopping every thread together (`stopAllThreadsOnSuspend`); the server does neither (from its source). Blocks until the next stop, the exit (`Exited`), a lost debugger connection (`Faulted`) or the timeout (`Running`). |
| `step_over`, `step_into`, `step_out` | `threadId?` (the thread of the last stop), `timeoutMs` (30000), `sessionId?` | `StopOutcome`. |
| `pause` `I` | `sessionId?` | `"pausing"`. Refused unless the target is running. Stops every thread. Best-effort. |
| `wait_for_any_stop` | `timeoutMs` (30000) | `{ sessionId, state, stop?, exitCode?, message? }` for the first session with an event nobody was waiting for (a stop, the exit, or a lost debugger: `Faulted`), or `{ "timedOut": true }`. A reported event is consumed; events that are no longer true are skipped. |

Only one resume may be in flight per session.

**Execution, measured.**

- `pause` stopped every thread, and `continue` resumed every thread: a second thread's
  counter did not move between two reads while stopped, and moved after `continue`.
  Resuming one thread alone was not tried: the server never asks for it.
- With `sessionId` omitted, the debug default-session rule applies to these tools too:
  the most recently stopped session, and an error naming the sessions when none has
  stopped yet.
- `exitCode` is debugpy's: a program killed by a signal is reported as 256 minus the
  signal's number (SIGKILL as 247, seen once on Linux).
- A `continue` that times out returns `Running` with a message that points to
  `wait_for_any_stop`, which then reports the stop. A process that ends while nobody
  waits is reported there as `Exited` with its exit code.

### Inspection (target stopped)

| Tool | Parameters (default) | Returns / semantics |
|---|---|---|
| `get_threads` `RO` | `sessionId?` | Array of `{ id, name }`: the debugger's thread ids. |
| `get_callstack` `RO` | `threadId?`, `startFrame` (0), `levels` (20), `sessionId?` | Array of `{ id, function, file?, line? }`; `id` is the `frameId` for the tools below. |
| `get_scopes` `RO` | `frameId`, `sessionId?` | Array of `{ name, variablesReference }`. |
| `get_variables` | `variablesReference`, `max` (100), `offset` (0), `sessionId?` | A page of `{ name, value, type, variablesReference }`. Paged by the server: debugpy ignores paging and cuts a large collection itself (of 1000 items it returned the first 100 of a list and the first 500 of a dict). Later items are reached with `evaluate`: a slice of a sequence, `list(d)[500:]` for a dict or a set. |
| `evaluate` `D` | `expression`, `frameId?` (top frame), `context?` (`repl`), `sessionId?` | `{ result, type, variablesReference }`. **Runs code in the target.** |
| `get_exception_info` | `threadId?`, `sessionId?` | `{ typeName, description, details? }` when stopped on an exception, otherwise `null`. |

`threadId` in this profile is **the debugger's** thread id, as reported in `stop` and
by `get_threads`. It is not the `osThreadId` of `get_stacks`; passing one for the other
is an error result. A `frameId` or `variablesReference` is valid only until the target
resumes; using one afterwards is an error result, enforced by the server because
debugpy itself still answers. `get_variables` and `get_exception_info` are not marked
read-only, because reading runs code of the target, which can change its state: to show
a value debugpy calls its `__repr__`, to expand an object it calls `dir()` and reads
every attribute, which runs property getters, and it writes an exception's description
with its `__str__`, at each call (from debugpy's source; all three measured in
`tests/unit/test_debug_profile.py`). The other inspection tools show only names, ids
and locations.

**Inspection, measured.**

- `get_variables` has no `total`, as in ClrVoyant: the page has `items`, `truncated`
  and `nextOffset`.
- An expression that fails in the target (a `NameError`, say) is not an error result:
  `evaluate` returns `{ error }` with the target's message, because the call itself
  worked.
- When the standard library is frozen (CPython 3.11 and later, by default), debugpy warns
  that frozen modules may make it miss breakpoints (the condition is from debugpy's
  source, `pydevd_file_utils.py`). An attached process prints the warning on its own
  stderr; for a launched one it was not in `get_output`, at the entry or at the exit
  (CPython 3.14, once). Breakpoints in the program were not missed.
- `get_stacks` and `list_tasks` read a target held stopped by the debugger (3.14 for
  `list_tasks`).
- `evaluate` takes `context` `repl`, `watch` or `hover`, not `clipboard`: in that context
  debugpy does not shorten a value, and a result of tens of megabytes jams debugpy in
  the target. A `result` longer than 32768 characters is cut and the answer carries
  `truncated: true`.
- `get_variables` on the same reference answers from what it read before, for as long as the
  target stays stopped. After an `evaluate` it reads values again (the expression may have
  changed them): a list appended to by `evaluate` is shown with the new item.
- What a call reads while the target resumes (another call's `continue` or step) is not
  returned: the call fails with a message to call again at the next stop, and the
  references it would have returned are not accepted later. Of two resumes sent at
  once, one is refused.

### Observe tools in a debug session

Enforced by the server (`tests/unit/test_both_engines.py`, `tests/unit/test_debug_profile.py`,
`tests/unit/test_probes.py`):

- `get_stacks` and `list_tasks` work in any state but `Exited`.
- `set_probe` and `remove_probe` are refused while the debugger holds the session
  `Stopped`; the error says to resume first. This is a rule, not a limit: a script
  injected while stopped does run (measured once), and the rule keeps the two engines
  from acting on the target at once. An armed probe is silent while every thread is
  stopped and captures again on resume; it still expires by the clock.
- The target holds only one script waiting to run, and a second one replaces the
  first (`tests/integration/test_cpython.py`). So `set_probe` is refused while an attach is under way, both during its own
  `timeoutMs` and while `debuggerPending` is true: a probe loader scheduled then would
  replace the debugger's script, and the attach would hang until debugpy gives up.
- For the same reason `debug_attach` is refused while a probe is `Pending` or
  `Removing`, and while a probe loader is still scheduled in the target without having
  run, which happens when a `Pending` probe is withdrawn before the target's main thread
  ran Python again. The debugger's script would replace that loader. The refusal ends
  once the server has seen the loader run (see [Files in the target](#files-in-the-target)).
- The debugger re-arms probes that had switched themselves off: a quiet probe is called
  again on `debug_attach` and on each change of breakpoints. The probe's own interval
  check keeps it from capturing before its interval has passed, at the price of extra
  calls.
- `close_session` ends the debugger first (detaching resumes a stopped target, so that
  the target can then remove its own probes; ending a launched process ends them with
  it), then the probes, even if ending the debugger failed. It returns the probes'
  message if some could not be removed yet; if ending the debugger failed, the call
  fails with that error instead, after the probes were handled. In the `debug` profile the server's shutdown
  does the same for every session; a session that fails to end does not stop the others.
- `restart_debugging` ends the old process's probes as `TargetExited`, keeps their
  captures readable, and numbers later probes after them in the new process.

`get_stacks` and `get_callstack` both show stacks and answer different questions.
`get_stacks` shows every thread at once on a target that keeps running or is stuck, and
gives nothing to navigate further. `get_callstack` exists only while the debugger holds
the target stopped and returns the frame ids that `get_scopes`, `get_variables` and
`evaluate` need.

### Differences from ClrVoyant

The main ones:

| Here | ClrVoyant | Why |
|---|---|---|
| `attach`, `session_status`, `close_session`, `get_instructions` | `debug_status`, `debug_stop`, `get_debug_instructions`; no session without a debugger | A session exists without a debugger. |
| `sessionId` required with several sessions in `observe` | Always defaults to the active session | Observing sessions never stop, so "most recently stopped" has no meaning; "most recently attached" picks the wrong worker silently. |
| `SessionInfo` has `startedAt`, `mode`, `python`, `capabilities` | Not present | Targets differ in what they support. |
| `get_captures` uses `afterSeq` | Offsets everywhere | Captures keep arriving and old ones are dropped; an offset would shift. ClrVoyant's data is frozen at a stop. |
| `debug_launch` takes `program` or `module`, and `python` | `program` (a built `.dll`) | How Python programs are started. |
| `debug_test` takes a pytest target | A test project and a filter | Different test runner. |
| `set_probe`'s `file` may be a suffix of whole path components | Absolute path | Paths inside a container are rarely known to the caller. `set_breakpoint` takes a path on disk, as the debugger needs. |
| `continue` and `pause` take no `threadId` | Optional `threadId` | They act on every thread (measured); debugpy resumes one thread alone only when asked with `singleThread` and with `stopAllThreadsOnSuspend` off (from its source). |
| `set_function_breakpoint` takes a bare name and returns neither location nor `verified` | Qualified names, location from symbols | What debugpy offers. |
| One `list_breakpoints` | Separate list for function breakpoints | One question, one tool. |
| One `list_tasks`, usable while running, in `observe` | Four task tools, target stopped | The reader returns the whole graph in one read. |
| No `list_methods` | `list_methods` | Python source is available to read. |
| `remove_breakpoint` takes `id` | `bpId` | Same name as the field that returns it. |
| `debug_attach` can return a session with `debuggerPending` | Not present | The debugger loads only when the target's main thread runs Python. |
| `set_auto_attach` needs `--allow-auto-attach` at the start of the server | No option | It opens debugpy's unauthenticated listener. |
| `raised`, `uncaught` and `userUnhandled` exception filters | `all`, `user-unhandled` | What debugpy offers. |

Values shown by `get_variables`, `evaluate` and `get_exception_info` are rendered by the
debugger, which calls the target's own `__repr__`, property getters and `__str__`: the
[value rules](#values-read-from-a-target) and redaction are promises of the `observe`
tools only.

## Typical loops

**A live service misbehaves (`observe`):**

1. `list_processes`, then `attach(pid)`; read `capabilities`.
2. `get_stacks` (and `list_tasks` on 3.14+): where is it now? A read shows where each
   thread or task is, not for how long (see [Paging](#paging)): say what was read, and
   what is inferred from it.
3. Not stuck but wrong: `set_probe(file, content=...)` at the suspect line.
4. `get_captures(timeoutMs=...)` to see the values at the next pass.
5. `remove_probe`, or let it expire; `close_session`.

**A bug reproduces locally (`debug`):**

1. `debug_launch(stopAtEntry=true)` or `debug_test`: without stopping at entry, a short
   program can finish before the first breakpoint is set.
2. `set_breakpoint(file, content=...)`, then `continue`.
3. `get_callstack`, `get_scopes`, `get_variables`; `step_*` to narrow it down.
4. `close_session`.

## Windows

The server and its targets are the same user on the same machine
([ADR-0005](adr/0005-windows-same-user-targets.md)). Every tool above exists, with the
same shapes; this is what differs. Measured on Windows 11 x64 with CPython 3.14.11
(server) and 3.11 and 3.14 (targets), by `tests/unit/test_winapi.py` and
`tests/unit/test_windows_live.py`, which CI also runs on `windows-latest` with CPython
3.11 to 3.14.

- **Which processes.** The server reaches what its user may open. Processes Windows
  does not let it open, as other users' usually are, are not listed. One it may open
  but not read, such as an elevated or protected process under a server that is not
  elevated, is listed without `isPython`: its stacks cannot be read and the debugger is
  refused. The elevated case follows from that rule and was not run.
- **The same process.** A process is its pid and its creation time. While the server
  acts on a pid it holds a handle to it, so that the pid cannot name another process.
- **Virtual environments.** A venv's `python.exe` is a launcher that starts the
  interpreter as its child: two processes. `list_processes` marks only the child as
  Python, and that is the one to attach to. `debug_launch` with such a `python` binds
  the session to the child, the process the debugger runs in. The default `python` is
  `python`, not `python3`.
- **The target's interpreter as a helper** (`list_tasks`, probes). It is the target's
  own `python.exe`, run as the server's user, which is the target's: in a Job Object
  that allows it no other process and ends it with the server, with an environment
  holding only `SYSTEMROOT`. A target whose interpreter is embedded in another program
  has neither.
- **Probe files.** The session's directory is made in the user's temporary folder (the
  server's `TMP`) and inherits its access. Probes are offered only when no account other
  than the user, SYSTEM and the Administrators can reach that folder or what is made in it;
  otherwise `attach` reports them unavailable and names who can (an installed tool may
  grant itself access to the user's folder). Whether the target disabled remote debugging is read from its
  command line only (`-X disable-remote-debug`): no documented call offers another
  process's environment and the server does not read it, so with `PYTHON_DISABLE_REMOTE_DEBUG` set, `attach` offers probes and
  `set_probe` ends `Failed` with "remote debugging is disabled in the target".
- **A line that runs continuously.** The probe's agent waits on files and timers, and
  while another thread runs Python each wait costs about one 15.6 ms timer tick to get
  the GIL back. On such a line, at `intervalMs` 100, it captured 1 to 2 times in a
  second where Linux captured 5 to 11. It never captures more than once per interval.
- **Debugger.** The adapter, and everything it starts, runs in a Job Object that
  Windows closes when the server ends, however it ends. `debug_attach` works before
  CPython 3.14 too, without gdb: debugpy injects a DLL of its own. A relative
  `file` in a breakpoint on an attached process is taken from the server's working
  directory, since another process's is not documented to be readable.
- **What is measured of the debugger.** What [What ends a debugger](#lifecycle) and
  [Observe tools in a debug session](#observe-tools-in-a-debug-session) promise is
  measured on Linux (`tests/unit/test_debug_profile.py`,
  `tests/unit/test_debug_adapter_faults.py`, `tests/unit/test_both_engines.py`, which do
  not run on Windows). On Windows, `tests/unit/test_windows_live.py` runs five cases of
  the debugger: a program launched through a venv launcher stops at a breakpoint; an
  attach followed by a detach leaves the process running; the children of an attached
  process run, also after the detach; an attached target stopped
  when its debugger dies runs again, and the session becomes `Faulted`; a server that
  dies takes its adapter and its launched program with it. The rest is intended
  behaviour there, not measured.
- **Not run:** the `py.exe` launcher, Microsoft Store and install-manager Pythons,
  free-threaded builds, Windows on ARM64, and a target elevated above its server.

## Open points

Each of these can change the text above.

- Attaching before 3.14 with `gdb` on versions other than 3.12.
- A second server on one target, other `sys.monitoring` users, worker models other than
  gunicorn's sync workers and Celery's prefork pool (gevent, threaded workers).
- Yama's modes 2 and 3 (mode 1 is CI's), musl, free-threaded builds, subinterpreters; on arm64,
  anything beyond the integration tests that CI runs there.
- A target that replaces its program without changing process id (`exec`): the session
  keeps its identity while everything read from it changes.
- Attaching to a process that already listens for a debugger on a network port is left
  out: such a session would have no local process to observe.
