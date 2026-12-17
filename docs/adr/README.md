# Architecture Decision Records

Each ADR captures one significant, hard-to-reverse decision: the context, the
choice, its consequences, and the alternatives we rejected.

**Rule for changes.** Do not rewrite a decision. When a decision still stands but its
consequences changed (a default moved, a limit was added, a pending item was resolved),
append a dated `## Update (YYYY-MM-DD)` section to the ADR and leave the original text
as it was. When a decision is reversed, add a new ADR that supersedes the old one and
mark the old one's status accordingly.

| # | Title | Status | Date |
|---|---|---|---|
| [0001](0001-one-server-profile-gated-capabilities.md) | One server, one contract, capabilities gated by profile | Accepted | 2026-12-10 |
| [0002](0002-server-written-in-python.md) | The server is written in Python | Accepted; superseded in part by 0006 | 2026-12-10 |
| [0003](0003-outside-reads-py-spy-and-stdlib.md) | Reads from outside the process use py-spy and the standard library's reader | Accepted; superseded in part by 0006 | 2026-12-10 |
| [0004](0004-a-session-for-every-target.md) | Every target is reached through a session, also when only observing | Accepted | 2026-12-10 |
| [0005](0005-windows-same-user-targets.md) | The server runs on Windows, for targets of its own user | Accepted | 2026-12-11 |
| [0006](0006-own-interpreter-acts-on-a-target-of-its-version.md) | The server's own interpreter reads and injects into a target of its CPython version | Accepted | 2026-12-14 |
| [0007](0007-probes-show-standard-money-and-time-types.md) | A probe shows the standard library's money and time types by value | Accepted | 2026-12-16 |
| [0008](0008-probes-show-what-container-subclasses-hold.md) | A probe shows what a subclass of a built-in container holds | Accepted | 2026-12-17 |

## Format

We use a lightweight [MADR](https://adr.github.io/madr/)-style template: Status,
Context, Decision, Consequences, Alternatives considered. Keep each ADR short —
one decision, the reasoning, the trade-off.
