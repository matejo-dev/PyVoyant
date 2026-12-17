# ADR-0008: A probe shows what a subclass of a built-in container holds

- **Status:** Accepted
- **Date:** 2026-12-17

## Context

A probe renders a `list`, `tuple`, `dict`, `set` or `frozenset` by value only when the
value's type is exactly that built-in type. An instance of a subclass was any other
object: its type name and the attributes stored in its instance dictionary or slots.
The rule was chosen because a subclass can override every way of being read
(`__iter__`, `items`, `__getitem__`, `__repr__`), and a probe must not run the target's
code.

The standard library's own containers are such subclasses, and they store their content
in the built-in part, where that rule does not look. Measured with PyVoyant 0.2.0 on
CPython 3.14.11: a `defaultdict`, a `Counter`, an `OrderedDict` and a named tuple showed
as `<defaultdict>`, `<Counter>`, `<OrderedDict>`, `<Pair>`, with no content. A
`collections.deque`, which extends no built-in container, showed as `<deque>`.

## Decision

An instance of a subclass of a built-in container shows, after its type name and before
its stored attributes, what it holds as that built-in type: `<defaultdict {'a': 1}>`.

- **Read with the built-in type's own methods, called on the type**: `dict.items(value)`,
  `list.__iter__(value)`, `tuple.__iter__(value)`. What the subclass defines is never
  looked up, so it never runs.
- **A named tuple shows its values under its field names**: `<Pair base='EUR',
  quote='SEK'>`. The names are the `_fields` found in the class's namespace, used only
  when they are a tuple of exact `str` as long as the value; otherwise the value shows
  as a plain tuple. A field is redacted by name like an attribute.
- **`collections.deque` joins the types of
  [ADR-0007](0007-probes-show-standard-money-and-time-types.md)**, under its rules:
  recognised by the name the type gives itself, read only through the `__iter__` the
  interpreter created for that very type in C. It shows as `deque([1, 'x'])`.
- The bounds are the ones of the built-in containers: 10 entries, 2 levels.

## Consequences

- What is shown is what the object stores, not what its methods would answer: a dict
  subclass that computes values in `__getitem__` or `__missing__` shows its stored
  entries only.
- The order is the built-in type's. An `OrderedDict` reordered with `move_to_end` shows
  the order of insertion, because it keeps its own order outside the dict
  (`tests/unit/test_agent.py`).
- A `defaultdict`'s factory and a `deque`'s maximum length are not shown.
- A subclass of `deque` shows no content: it does not give itself that name, and `deque`
  is not a built-in container.
- The text of such a value changes shape: `<Listish note='kept'>` becomes
  `<Listish [1, 2] note='kept'>`.

## Alternatives considered

- **Name the standard library's subclasses one by one**, as ADR-0007 does for its types.
  Rejected: the content sits in the built-in part for every subclass, the target's own
  included, and reading it there needs no trust in the subclass at all.
- **Show an `OrderedDict` in its own order.** Rejected for now: its order is kept in a
  structure that only its own methods read. Showing the stored order and saying so is
  true; a second way of reading would be one more type to recognise by name.
- **Leave the rule, and document the limit.** That was the state until now. Rejected:
  these are among the most common containers in Python programs, and a probe on a line
  that uses one showed nothing of it.
