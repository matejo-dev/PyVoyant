# ADR-0007: A probe shows the standard library's money and time types by value

- **Status:** Accepted
- **Date:** 2026-12-16

## Context

A probe renders the local variables of a running service inside that service, and must
not run the service's code while doing so: no `__repr__`, no property, no attribute
lookup. Until now it therefore showed by value only the exact built-in types, and every
other object as its type name and stored attributes.

`decimal.Decimal` and the `datetime` module's types are written in C and store nothing
in an instance dictionary or in slots, so they showed as a bare name: `per_kg=<Decimal>`,
`valid_to=<datetime>` (seen in a capture taken on CPython 3.14.11 with PyVoyant 0.2.0).
These are the types a service keeps amounts and deadlines in. A probe exists for the
process that is alive and wrong, and what is wrong there is usually a number or a time.

The text these types give of themselves cannot simply be asked for. Asking any value
for its text runs its class's code. And a `datetime` that has a time zone asks that zone
for its own text and its offset: a zone written in Python, as pytz and dateutil have, is
code of the target.

## Decision

A probe renders by value `decimal.Decimal`, `datetime.date`, `datetime.time`,
`datetime.datetime`, `datetime.timedelta` and `datetime.timezone`, as Python writes them,
and `zoneinfo.ZoneInfo` by its key, under three rules.

1. **Recognised by the name the type gives itself, not by import.** The agent does not
   import these modules into the target. The type's module and name are read with
   `type`'s own descriptors.
2. **Shown only through what the interpreter created for a type written in C.** The
   name proves nothing, so each method used is taken from the type's own namespace and
   used only if it is the C kind of descriptor and belongs to that very type. A subclass,
   a class of the target that takes the same name, and the pure Python fallbacks of these
   modules have a function there instead: they stay any other object.
3. **A time zone is read, never asked.** The zone of a `datetime` or a `time` is taken
   as stored and rendered under these same rules, next to the text of a copy of the value
   without it. A `timezone` shows its offset and not its name, which may be an instance
   of a `str` subclass of the target.

## Consequences

- A capture shows `Decimal('0.19')`, `datetime.datetime(2026, 12, 16, 8, 30,
  tzinfo=datetime.timezone.utc)`, `datetime.timedelta(seconds=300)`.
- Showing a `Decimal` reads the decimal context of the thread that runs the probed line.
  If the thread had none, that creates it, as a copy of `decimal.DefaultContext`: what
  the thread's first decimal operation would do. A program that changes
  `decimal.DefaultContext` after a capture and before that thread's first decimal
  operation gets, in that thread, the context from before the change. The contract says
  so, and a test fails when a CPython release removes the effect
  (`tests/unit/test_agent.py`).
- A zone written in Python shows as its type and stored attributes, not as an offset.
- `get_stacks` is unchanged: py-spy reads its values from outside the process and shows
  these types as a type and an address.
- Other types written in C that store nothing readable still show as a bare name.
  Adding one is a change to this list, with the same three rules and a test that no code
  of the target runs.

## Alternatives considered

- **Import `decimal` and `datetime` in the agent and compare types by identity.**
  Simpler to read. Rejected: an import loads a module into a process that may never have
  used it, and it is resolved along the target's own path, where a file of the target
  with that name is found first and run.
- **Show any type written in C through its own text.** Rejected: nothing bounds what
  such a type does to produce it. It may call back into Python code or take time in
  proportion to its data, on the thread that runs the probed line.
- **Build a `Decimal`'s text from `as_tuple()`**, which reads no context. Rejected: it
  would write the number's text format a second time, and a digit shown wrong is worse
  than a context created early.
- **Leave it, and document the limit.** That was the state until now. Rejected: it leaves
  the probe blind to the values it is most often installed to read.
