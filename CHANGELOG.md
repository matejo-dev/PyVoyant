# Changelog

All notable changes to PyVoyant are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). The project is pre-1.0:
minor versions may contain breaking changes, and they are listed first.

To release: set `__version__` in `src/pyvoyant/__init__.py` and move the entries below
`[Unreleased]` under the new version, through a pull request; once merged, tag the merge
commit with the same version (`v<version>`). The release workflow fails if the tag
differs from `__version__` (see `.github/workflows/release.yml`).

## [Unreleased]

## [0.3.2] - 2026-12-23

If you use `debug_attach`, update: the first fix below is about a process that stays
damaged after the debugger has left it.

### Changed

- **The documentation was checked against the code and corrected**, the tool contract above
  all, with the playbook and the descriptions of `list_processes`, `debug_test` and
  `get_variables`.

### Fixed

- **After `debug_attach`, the attached process could no longer start Python children.**
  Each child started with `subprocess`, `multiprocessing`'s spawn or `os.fork` waited
  forever for a debugger that nobody sent, also after the session was closed, until the
  process was restarted. Children now run, without a debugger. A process that an earlier
  version attached to is repaired by attaching to it again with this one.
- **A probe showed the value of a secret held under a key that is not a plain `str`**: a
  `bytes` key (`{b"authorization": ...}`) or a member of a `StrEnum`. Such keys are now
  matched against the redaction list as any other.
- **A process whose Python was replaced on disk by an upgrade was taken for one that is not
  Python**: `list_processes` left it out and `attach` refused it. It is listed now, and
  each capability says that the program is no longer on disk.
- **With `lldb` and no `gdb` next to the server, `debug_attach` was offered on CPython older
  than 3.14 and then failed.** Only `gdb` counts now, and the messages name only it.
- **`get_exception_info` could return the exception of a stop that was already over**, when
  another call resumed the target meanwhile. It now fails with a message to call again at
  the next stop, as the other reading tools do.

## [0.3.1] - 2026-12-23

No code of the server changes in this version, nor do the dependencies `pip` installs with
it.

### Changed

- **The README links the two articles about PyVoyant**, and says precisely what a probe
  does not run in the target: the code of the target's own classes (no `__repr__`,
  property or method).
- **The locked dependencies are updated**, for who installs from `requirements.txt` or
  builds the Kubernetes sidecar image: `sse-starlette` 4.0.1, `uvicorn` 0.58.0,
  `opentelemetry-api` 1.46.2 and `python-multipart` 0.0.36.

### Fixed

- **The Kubernetes example said that the sidecar's CPython does not have to match the
  target's.** Where the node's kernel restricts tracing, listing tasks and probes need the
  same major and minor version ([ADR-0006](docs/adr/0006-own-interpreter-acts-on-a-target-of-its-version.md)).

## [0.3.0] - 2026-12-17

### Added

- **A probe shows `Decimal`, dates, times and durations by value.** A capture showed the
  standard library's money and time types as a bare type name (`per_kg=<Decimal>`,
  `valid_to=<datetime>`), which hid the amounts and the deadlines of the service being
  observed. They now read as Python writes them: `Decimal('0.19')`,
  `datetime.datetime(2026, 12, 16, 8, 30, tzinfo=datetime.timezone.utc)`,
  `datetime.timedelta(seconds=300)`; a `zoneinfo.ZoneInfo` shows its key. Still no code
  of the target runs, and nothing is imported into it: only what the interpreter
  implements in C for exactly these types is used, and a time zone written in Python is
  shown as any other object, not asked for its offset. `get_stacks` is unchanged: its
  values are read from outside the process by py-spy. See the contract's
  [value rules](docs/tool-contract.md#values-read-from-a-target) and
  [ADR-0007](docs/adr/0007-probes-show-standard-money-and-time-types.md).

- **A probe shows what `defaultdict`, `Counter`, `OrderedDict`, named tuples and
  `deque` hold.** A capture showed an instance of a subclass of a built-in container as
  its type name and stored attributes only: `<defaultdict>`, `<Pair>`. It now also
  shows the content, `<defaultdict {'a': 1}>`, and a named tuple with its field names,
  `<Pair base='EUR', quote='SEK'>`; a `collections.deque` reads `deque([1, 'x'])`. The
  content is read with the built-in type's own methods, never the subclass's: still no
  code of the target runs, and what is shown is what the object stores, in the order
  the built-in type keeps. See the contract's
  [value rules](docs/tool-contract.md#values-read-from-a-target) and
  [ADR-0008](docs/adr/0008-probes-show-what-container-subclasses-hold.md).

### Changed

- **The project calls itself alpha, no longer pre-alpha** (README, CONTRIBUTING, SECURITY,
  the bug report template and the PyPI classifier). The README's status line now says what
  can still change: the tool contract, in any minor version before 1.0. No code changes.

## [0.2.0] - 2026-12-14

### Added

- **`list_tasks` can group tasks by stack and filter them by function**, so that a service
  with hundreds of asyncio tasks fits one read. `groupBy: "stack"` returns one item per
  distinct coroutine stack, with a count and up to five sample task ids; `function` keeps
  the tasks with a frame of that function. The whole read is filtered and grouped before
  it is paged, and `tasksRead`, `tasksMatched` and `tasksInPage` say what a page covers.
  Without the new parameters the result is unchanged. On a service with 306 tasks the
  grouped result was 2,184 bytes, against 241,801 ungrouped (measured through the server,
  see the contract). ([#11](https://github.com/matejo-dev/PyVoyant/issues/11))

### Changed

- **`get_variables` and `get_exception_info` are no longer marked read-only** (`debug`
  profile). Reading through debugpy runs the target's code: `__repr__`, property getters
  when an object is expanded, `str()` of the exception. They are now non-read-only,
  non-destructive and non-idempotent: a client that asks before running tools that are not
  read-only now asks for these two as well. The behaviour does not change.
- **The `observe` playbook says what one read proves, and what it cannot**: a read shows
  where a thread or task is, not for how long; `awaitedBy` says who waits for a task, not
  what the task waits for (two tasks deadlocked on each other's locks show no link); no
  captures means no capture was returned, not that the line did not run. The contract
  states the same, and which moment a result refers to.
  ([#10](https://github.com/matejo-dev/PyVoyant/issues/10))

### Fixed

- **`set_probe` checks a refused `probes` capability again.** A refusal recorded at
  `attach` for a reason that had passed since (the helper did not answer, say) kept
  refusing every `set_probe` with that old reason until `session_status` was called. Now
  a probe is set once the reason has passed, and a refusal carries the reason true now.
  ([#12](https://github.com/matejo-dev/PyVoyant/issues/12))

## [0.1.1] - 2026-12-14

### Added

- The packaged README names the server's entry in the official MCP registry
  (`mcp-name: io.github.matejo-dev/pyvoyant`), which the registry needs to verify the
  package. No code changes.

## [0.1.0] - 2026-12-14

First release on PyPI: `pip install pyvoyant` (observe profile) or
`pip install "pyvoyant[debug]"` (debug profile).

[Unreleased]: https://github.com/matejo-dev/PyVoyant/compare/v0.3.2...HEAD
[0.3.2]: https://github.com/matejo-dev/PyVoyant/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/matejo-dev/PyVoyant/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/matejo-dev/PyVoyant/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/matejo-dev/PyVoyant/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/matejo-dev/PyVoyant/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/matejo-dev/PyVoyant/releases/tag/v0.1.0
