"""The probe agent: the code that runs INSIDE the target process.

The server never imports this module for its own use. It copies this file into the
session's directory in the target's filesystem, and a small loader injected with
``sys.remote_exec`` executes it in the target's interpreter (see pyvoyant.probes). It
imports only the standard library, and must keep working in a process it knows nothing
about. What it promises (docs/tool-contract.md, "Observe: line probes"):

- A value is rendered by value only if its type is exactly a built-in one, with that
  type's own methods, or one of the standard library's value types (Decimal and the
  datetime module's, deque), through the methods the interpreter itself implements for
  them in C; any other object shows its type name and the attributes stored in its
  instance dictionary or slots, read through the type's own descriptors, never by
  attribute lookup. An instance of a subclass of a built-in container also shows what
  it holds, read with the built-in type's own methods, not the subclass's. No method
  written in Python is ever called on a value.
- Every limit is enforced here, so that it holds when the server has gone away: expiry,
  number of captures, interval, number of probes, install rate, bytes waiting on disk.
- After a capture the line is switched off (DISABLE), and this agent's own thread
  re-arms the function's code object for this tool only, never with the process-wide
  ``restart_events()``.
- An error ends the probe as Failed and is never raised into the target's code;
  KeyboardInterrupt and SystemExit raised while capturing are passed on untouched.

Files in the session's directory: ``req-<id>.json`` (an install request from the
server), ``stop-<id>`` (a removal), ``closed`` (the session is closed); written here:
``agent.json``, ``probe-<id>.json`` (a probe's status), ``cap-<id>-<n>.jsonl``
(captures, one JSON object per line).
"""

import contextlib
import gc
import json
import os
import stat
import sys
import threading
import time
import types

# Set by the loader to the version the server gives this file (a hash of its bytes): an
# agent left in a process by another release of the server then refuses its requests,
# instead of reading files whose meaning may have changed.
VERSION = "unset"
MODULE_NAME = "_pyvoyant_agent"
TOOL_NAME = "pyvoyant"
# PEP 669 assigns 0, 1, 2 and 5 (debugger, coverage, profiler, optimizer); 3 and 4 are free.
TOOL_IDS = (4, 3)
MAX_ARMED = 8
MAX_INSTALLS_PER_MINUTE = 10
PENDING_LIMIT = 4 * 1024 * 1024
SOURCE_LIMIT = 16 * 1024 * 1024
REQUEST_LIMIT = 256 * 1024  # one install request as the server encodes it; it checks too
MAX_TEXT = 200
MAX_ENTRIES = 10
MAX_DEPTH = 2
MAX_VARIABLES = 50
MAX_VALUE = 1000
MAX_STACK = 20
MAX_CANDIDATES = 10
TICK_SECONDS = 0.1
CUT = "...<cut>"
REDACTED = "<redacted>"

_M = getattr(sys, "monitoring", None)
_GETSET = types.GetSetDescriptorType
_MEMBER = types.MemberDescriptorType
_SLOT = types.WrapperDescriptorType  # what a type written in C has for __repr__
_METHOD = types.MethodDescriptorType  # what a type written in C has for a method
# The type's own descriptors, called directly: an attribute lookup on a class could
# reach a metaclass property, which is code of the target.
_qualname = type.__dict__["__qualname__"].__get__
_mro = type.__dict__["__mro__"].__get__
_namespace = type.__dict__["__dict__"].__get__
_module = type.__dict__["__module__"].__get__

# State. This module object lives in sys.modules under MODULE_NAME for the lifetime of
# the target, so that every later injection finds the probes already armed.
_lock = threading.Lock()
_probes = {}  # (base, probe id) -> _Probe, until finalized
_locations = {}  # (id(code), line) -> tuple of _Probe; replaced, never mutated in place
_codes = {}  # id(code) -> [code, set of _Probe]
_fired = set()  # id(code) of probed lines that fired since their code was last re-armed
_attempts = []  # monotonic times of install attempts
_tool = None
_thread = None
_runs = 0
_fork_hook = False


class _Refused(Exception):
    """An install that cannot be done; the message is the probe's error."""


def _normalise(name):
    return name.lower().replace("_", "").replace("-", "")


def _secret(name, entries):
    """Whether ``name`` is on the list: a ``str``, ``bytes`` (a raw HTTP header's name) or an
    instance of a subclass of either (a ``StrEnum`` member), read with the built-in type's own
    methods only."""
    for klass in _mro(type(name)):
        if klass is str:
            text = str.__str__(name)  # an exact str, also from a subclass
            break
        if klass is bytes:
            text = bytes.decode(name, "latin-1")  # any byte decodes
            break
    else:
        return False
    normalised = _normalise(text)
    return any(entry in normalised for entry in entries)


# --- Rendering values without running the target's code ------------------------------


def _type_name(kind):
    return _qualname(kind)  # type's own getter: always a str, never the target's code


def _text(value):
    shown = str.__repr__(value[:MAX_TEXT])
    return shown + CUT if len(value) > MAX_TEXT else shown


def _marks(kind):
    """Opening and closing text of an exact built-in container type, else None.

    Compared by identity only: looking a type up in a dict or a tuple would hash or
    compare it, which runs its metaclass's ``__hash__`` or ``__eq__``, code of the target.
    """
    if kind is list:
        return "[", "]"
    if kind is tuple:
        return "(", ")"
    if kind is dict or kind is set:
        return "{", "}"
    if kind is frozenset:
        return "frozenset({", "})"
    return None


def _own_names(klass):
    """The class's own namespace, keeping only keys that are exact ``str``.

    A namespace given to ``type()`` can hold a ``str`` subclass as a key; looking a name
    up next to it could call that key's ``__eq__``. Copying with an identity check on
    the key's type, then looking up in the copy, never does.
    """
    return {name: item for name, item in _namespace(klass).items() if type(name) is str}


def render(value, entries, depth=0):
    """Text for ``value`` under the contract's value rules."""
    kind = type(value)
    if value is None:
        return "None"
    if kind is bool:
        return "True" if value else "False"
    if kind is int:
        if int.bit_length(value) > 4000:  # beyond what the interpreter turns into digits cheaply
            return "+bigint" if value > 0 else "-bigint"
        digits = int.__repr__(value)
        return digits if len(digits) <= MAX_TEXT else digits[:MAX_TEXT] + CUT
    if kind is float:
        return float.__repr__(value)
    if kind is str:
        return _text(value)
    if kind is bytes:
        shown = bytes.__repr__(value[:MAX_TEXT])
        return shown + CUT if len(value) > MAX_TEXT else shown
    marks = _marks(kind)
    if marks is not None:
        return _container(value, kind, marks, entries, depth)
    shown = _standard(value, kind, entries, depth)
    return _object(value, kind, entries, depth) if shown is None else shown


def _container(value, kind, marks, entries, depth, walk=None):
    """Text for what ``value`` holds as a ``kind``, an exact built-in container type.

    ``value`` is a ``kind`` or an instance of a subclass of it: it is read with
    ``kind``'s own methods, so what a subclass does in ``__iter__`` or ``items`` never runs.
    For a container that is not built in, ``walk`` is its own way to be read (see _standard).
    """
    opening, closing = marks
    if depth >= MAX_DEPTH:
        return opening + "..." + closing
    parts = []
    try:
        if kind is dict:
            for key, item in dict.items(value):
                if len(parts) == MAX_ENTRIES:
                    parts.append(CUT)
                    break
                shown = REDACTED if _secret(key, entries) else render(item, entries, depth + 1)
                parts.append(render(key, entries, depth + 1) + ": " + shown)
        else:
            for item in (walk or kind.__iter__)(value):
                if len(parts) == MAX_ENTRIES:
                    parts.append(CUT)
                    break
                parts.append(render(item, entries, depth + 1))
    except RuntimeError:  # changed size while another thread was reading it
        parts.append("<changed while read>")
    if kind is tuple and len(parts) == 1:
        return "(" + parts[0] + ",)"
    return opening + ", ".join(parts) + closing


def _native(kind, name, expected):
    """The type's own ``name`` if the interpreter created it for a type written in C.

    ``expected`` is the kind of descriptor such a type has there. A class written in
    Python has a function or a property instead, and that is never called.
    """
    found = _own_names(kind).get(name)
    # __objclass__: a descriptor borrowed from another C type would refuse this value.
    return found if type(found) is expected and found.__objclass__ is kind else None


def _standard(value, kind, entries, depth):
    """Text for a value of the standard library's money and time types, else None.

    The type is recognised by the name it gives itself, so the agent imports neither
    ``decimal`` nor ``datetime`` into a target that may not use them, and may have a
    file of its own under such a name. The name alone proves nothing: the value is
    shown only through descriptors that are the C kind (see _native), looked up in the
    type's own namespace. A subclass, a class of the target that takes the same name,
    and the pure Python fallbacks of these modules are therefore any other object.
    """
    try:
        module = _module(kind)
    except Exception:  # a class created where no module name was in scope has none
        return None
    if type(module) is not str:
        return None
    name = _type_name(kind)
    if module == "zoneinfo" and name == "ZoneInfo":
        key = _native(kind, "key", _MEMBER)
        if key is None:
            return None
        return "zoneinfo.ZoneInfo(key=" + render(key.__get__(value, kind), entries, depth + 1) + ")"
    if module == "collections" and name == "deque":
        walk = _native(kind, "__iter__", _SLOT)
        return None if walk is None else _container(value, kind, ("deque([", "])"), entries, depth, walk)
    if module == "decimal" and name == "Decimal":
        shown = _native(kind, "__repr__", _SLOT)
        if shown is None:
            return None
        text = shown(value)
        return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + CUT
    if module != "datetime":
        return None
    shown = _native(kind, "__repr__", _SLOT)
    if shown is None:
        return None
    if name == "date" or name == "timedelta":
        return shown(value)
    if name == "timezone":
        # Its own text would also show its name, which can be a str subclass of the target.
        offset = _native(kind, "utcoffset", _METHOD)
        if offset is None:
            return None
        inner = render(offset(value, None), entries, depth + 1)
        return (
            "datetime.timezone.utc"
            if inner == "datetime.timedelta(0)"
            else "datetime.timezone(" + inner + ")"
        )
    if name == "datetime" or name == "time":
        # With a time zone, the type's own text asks the zone for its text and its offset:
        # code of the target. The zone is read as stored and rendered under these same
        # rules, next to the text of a copy of the value without it.
        zone = _native(kind, "tzinfo", _GETSET)
        without = _native(kind, "replace", _METHOD)
        if zone is None or without is None:
            return None
        stored = zone.__get__(value, kind)
        if stored is None:
            return shown(value)
        return (
            shown(without(value, tzinfo=None))[:-1] + ", tzinfo=" + render(stored, entries, depth + 1) + ")"
        )
    return None


def fields(value, kind):
    """(name, value) of what an object stores in its instance dictionary and slots.

    Read with the descriptors the interpreter itself created for the class (a C
    ``getset`` for ``__dict__``, a ``member`` for each slot): a property or a
    ``__getattr__`` of the target is never consulted.
    """
    found = []
    seen_dict = False
    for klass in _mro(kind):
        space = _own_names(klass)
        descriptor = space.get("__dict__")
        if not seen_dict and type(descriptor) is _GETSET:
            seen_dict = True
            try:
                stored = descriptor.__get__(value, kind)
            except Exception:
                stored = None
            if type(stored) is dict:
                for name, item in dict.items(stored):
                    if type(name) is str:
                        found.append((name, item))
        slots = space.get("__slots__")
        if type(slots) is str:
            slots = (slots,)
        if type(slots) is not tuple and type(slots) is not list:  # identity: see _marks
            continue
        owner = _type_name(klass).rpartition(".")[2].lstrip("_")
        for slot in slots:
            if type(slot) is not str or slot in ("__dict__", "__weakref__"):
                continue
            mangled = "_" + owner + slot if slot.startswith("__") and not slot.endswith("__") else slot
            member = space.get(mangled)
            if type(member) is _MEMBER:
                with contextlib.suppress(AttributeError):  # an empty slot
                    found.append((slot, member.__get__(value, kind)))
    return found


def _held(value, kind, entries, depth):
    """What an instance of a subclass of a built-in container holds, as text, else None.

    A named tuple is shown with the names its class lists in ``_fields``, read from the
    class's namespace: ``base='EUR', quote='SEK'``. Any other subclass shows what it holds
    as the built-in type would: ``{'a': 1}`` for a defaultdict.
    """
    for klass in _mro(kind):
        marks = _marks(klass)
        if marks is not None:
            break
    else:
        return None
    if klass is tuple:
        for owner in _mro(kind):
            names = _own_names(owner).get("_fields")
            if type(names) is not tuple or len(names) != tuple.__len__(value):
                continue
            parts = []
            for name, item in zip(names, tuple.__iter__(value), strict=True):  # same length, checked above
                if type(name) is not str:
                    break
                if len(parts) == MAX_ENTRIES:
                    parts.append(CUT)
                    return ", ".join(parts)
                shown = REDACTED if _secret(name, entries) else render(item, entries, depth + 1)
                parts.append(name + "=" + shown)
            else:
                return ", ".join(parts)
    return _container(value, klass, marks, entries, depth)


def _object(value, kind, entries, depth):
    name = _type_name(kind)
    if depth >= MAX_DEPTH:
        return "<" + name + ">"
    held = _held(value, kind, entries, depth)
    parts = []
    for attribute, item in fields(value, kind):
        if len(parts) == MAX_ENTRIES:
            parts.append(CUT)
            break
        shown = REDACTED if _secret(attribute, entries) else render(item, entries, depth + 1)
        parts.append(attribute + "=" + shown)
    stored = ", ".join(parts)
    return "<" + " ".join(part for part in (name, held, stored) if part) + ">"


def variables(frame, entries):
    """The frame's arguments and local variables, as the server returns them."""
    code = frame.f_code
    count = code.co_argcount + code.co_kwonlyargcount
    count += bool(code.co_flags & 0x04) + bool(code.co_flags & 0x08)  # *args, **kwargs
    arguments = set(code.co_varnames[:count])
    shown = []
    truncated = False
    for name, value in frame.f_locals.items():
        if type(name) is not str:
            continue
        if len(shown) == MAX_VARIABLES:
            truncated = True
            break
        if _secret(name, entries):
            text = REDACTED
        else:
            try:
                text = render(value, entries)
            except Exception as error:  # a value that cannot be read is shown as such
                text = "<unreadable: " + type(error).__name__ + ">"
            if len(text) > MAX_VALUE:
                text = text[:MAX_VALUE] + CUT
        variable = {"name": name, "value": text}
        if name in arguments:
            variable["argument"] = True
        shown.append(variable)
    return shown, truncated


def _thread_name():
    thread = threading._active.get(threading.get_ident())
    if thread is None:
        return None
    for name, value in fields(thread, type(thread)):
        if name == "_name" and type(value) is str:
            return value[:MAX_TEXT]
    return None


def capture(frame, probe_id, entries):
    """One capture of ``frame``, just before its current line runs."""
    shown, truncated = variables(frame, entries)
    stack = []
    current = frame
    while current is not None and len(stack) < MAX_STACK:
        code = current.f_code
        stack.append({"function": code.co_name, "file": code.co_filename, "line": current.f_lineno})
        current = current.f_back
    taken = {
        "probeId": probe_id,
        "time": time.time(),
        "osThreadId": threading.get_native_id(),
        "function": frame.f_code.co_name,
        "file": frame.f_code.co_filename,
        "line": frame.f_lineno,
        "locals": shown,
        "stack": stack,
    }
    name = _thread_name()
    if name is not None:
        taken["threadName"] = name
    if truncated:
        taken["localsTruncated"] = True
    return taken


# --- Finding the code to probe ---------------------------------------------------------


_WINDOWS_PATHS = os.sep == "\\"


def _base_name(path, windows=_WINDOWS_PATHS):
    """The file name of ``path``, compared as _matches compares."""
    if windows:
        return path.replace("\\", "/").rpartition("/")[2].lower()
    return path.rpartition("/")[2]


def _matches(path, wanted, windows=_WINDOWS_PATHS):
    """Whether the code file ``path`` is the file the caller named: that path, or a path
    ending with it. On Windows either separator and any letter case name the same file
    (C:\\App\\main.py is c:/app/MAIN.py), and a path from a drive or a share is absolute."""
    if windows:
        path, wanted = path.replace("\\", "/").lower(), wanted.replace("\\", "/").lower()
        if wanted[1:3] == ":/" or wanted.startswith("//"):
            return path == wanted
    elif wanted.startswith("/"):
        return path == wanted
    return path == wanted or path.endswith("/" + wanted)


def loaded_code(wanted):
    """Code objects of loaded functions whose file matches, grouped by file; and every file seen.

    Nested code (inner functions, comprehensions, lambdas) is reached through the
    constants of its enclosing code, so it is found before it ever ran.
    """
    by_file = {}
    files = set()
    seen = set()
    pending = []
    for found in gc.get_objects():
        # type() and not isinstance(): isinstance may consult a __class__ property.
        if type(found) is types.FunctionType:
            pending.append(found.__code__)
    while pending:
        code = pending.pop()
        if id(code) in seen:
            continue
        seen.add(id(code))
        path = code.co_filename  # a str: code objects accept nothing else
        files.add(path)
        if _matches(path, wanted):
            by_file.setdefault(path, []).append(code)
        for constant in code.co_consts:
            if type(constant) is types.CodeType:
                pending.append(constant)
    return by_file, files


def _resume_offset(code):
    """Offset of the first RESUME: what comes before it is the function's prologue."""
    import opcode  # only on an install, and only the interpreter's own module

    resume = opcode.opmap["RESUME"]
    raw = code.co_code
    return next((offset for offset in range(0, len(raw), 2) if raw[offset] == resume), -1)


def fires(code, line):
    """Whether a LINE event can happen on ``line`` of ``code``.

    The line of a ``def`` is in the function's line table but produces no event: its
    instructions all belong to the prologue (measured on CPython 3.14, which also gives
    no event for the body of a one-line function).
    """
    prologue = _resume_offset(code)
    return any(number == line and start > prologue for start, _end, number in code.co_lines())


def _lines(code):
    return {number for _start, _end, number in code.co_lines() if number is not None}


def _read_regular(path, limit):
    """At most ``limit + 1`` bytes of a regular file, opened without blocking.

    A code object's file name can be anything (``/dev/stdin``, a FIFO): opened normally,
    such a file would block the target's main thread, which is where installs run.
    """
    # getattr: Windows has neither flag (nor FIFOs among the files code comes from).
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags | getattr(os, "O_BINARY", 0))
    with open(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise _Refused(f"{path} is not a regular file")
        return source.read(limit + 1)


def _source_lines(path):
    data = _read_regular(path, SOURCE_LIMIT)
    if len(data) > SOURCE_LIMIT:
        raise _Refused(f"{path} is larger than {SOURCE_LIMIT // (1024 * 1024)} MiB")
    return data.decode("utf-8", "replace").splitlines()


def _choose(path, content, line):
    """The line holding ``content`` in the target's own copy of the file."""
    try:
        rows = _source_lines(path)
    except OSError as error:
        raise _Refused(f"{path} could not be read by the target: {error.strerror}") from None
    wanted = content.strip()
    found = [number for number, row in enumerate(rows, 1) if row.strip() == wanted]
    if not found:
        raise _Refused(
            f"no line of {path} is exactly the given content (compared without surrounding spaces)"
        )
    if len(found) == 1:
        return found[0]
    if line is not None:
        distance = sorted(found, key=lambda number: abs(number - line))
        if abs(distance[0] - line) < abs(distance[1] - line):
            return distance[0]
    listed = ", ".join(str(number) for number in found[:MAX_CANDIDATES])
    raise _Refused(f"the content is on several lines of {path} ({listed}): pass line to choose one")


def resolve(wanted, content, line):
    """(path, line, code objects) for a request, or _Refused with the candidates."""
    by_file, files = loaded_code(wanted)
    if not by_file:
        base = _base_name(wanted)
        similar = sorted(path for path in files if _base_name(path) == base)[:MAX_CANDIDATES]
        hint = "; loaded files with that name: " + ", ".join(similar) if similar else ""
        raise _Refused(f"no loaded function comes from a file matching {wanted}{hint}")
    if len(by_file) > 1:
        listed = ", ".join(sorted(by_file)[:MAX_CANDIDATES])
        raise _Refused(f"{wanted} matches several loaded files ({listed}): pass a longer path")
    ((path, codes),) = by_file.items()
    if content is not None:
        line = _choose(path, content, line)
    # The def line of a function fires in the code that defines it (the module or an
    # enclosing function, once, when the def runs), never in the function itself: refuse
    # it rather than arm a line that does not mean what the caller asked for.
    starts = [
        code
        for code in codes
        if not code.co_name.startswith("<") and line in _lines(code) and not fires(code, line)
    ]
    chosen = [code for code in codes if fires(code, line)]
    if chosen and not starts:
        return path, line, chosen
    if starts or any(line in _lines(code) for code in codes):
        raise _Refused(
            f"line {line} of {path} starts a function (its def) and produces no event: "
            "choose a line of its body"
        )
    nearby = sorted({number for code in codes for number in _lines(code)}, key=lambda n: abs(n - line))
    listed = ", ".join(str(number) for number in sorted(nearby[:5]))
    raise _Refused(f"no loaded function contains line {line} of {path}; lines with code nearby: {listed}")


# --- Probes ------------------------------------------------------------------------------


class _Probe:
    def __init__(self, base, request, path, line, codes, entries):
        self.base = base
        self.probe_id = request["probeId"]
        self.path = path
        self.line = line
        self.codes = codes
        self.entries = entries
        self.functions = sorted({code.co_qualname for code in codes})
        self.interval = request["intervalMs"] / 1000
        self.max_captures = request["maxCaptures"]
        self.expires = time.monotonic() + (request["expiresAt"] - time.time())
        self.lock = threading.Lock()
        self.state = "Armed"
        self.end_reason = None
        self.error = None
        self.last = None
        self.captured = 0
        self.calls = 0  # how often the line called back: the cost the re-arming bounds
        self.in_flight = 0
        self.queue = []
        self.written = 0
        self.dropped = 0
        self.files = 0
        self.install_ms = None
        self.changed = True

    def take(self, now):
        """Whether to capture now: counted and decided under the lock (never waited for)."""
        if not self.lock.acquire(False):
            return False
        try:
            self.calls += 1
            if self.state != "Armed":
                return False
            if now >= self.expires:
                self._end("Expired")
                return False
            if self.last is not None and now - self.last < self.interval:
                return False
            self.last = now
            self.captured += 1
            self.in_flight += 1
            if self.captured >= self.max_captures:
                self._end("MaxCaptures")
            return True
        finally:
            self.lock.release()

    def record(self, taken):
        with self.lock:
            if taken is not None:
                self.queue.append(taken)
            self.in_flight -= 1
            self.changed = True

    def _end(self, reason, error=None):
        if self.state == "Armed":
            self.state = "Ended"
            self.end_reason = reason
            self.error = error
            self.changed = True

    def end(self, reason, error=None):
        with self.lock:
            self._end(reason, error)

    def status(self):
        # The server takes "Ended" as final: once it has collected what the status says
        # was written, it tells its client that nothing more will arrive. A capture taken
        # just before the end may still be in flight or queued, so the end is shown only
        # once every capture taken is written or dropped. Read without the lock, which
        # take() never waits for: it would skip a capture instead. The order makes that
        # safe: take() raises in_flight before it ends the probe, and record() queues a
        # capture before it lowers in_flight.
        state = self.state
        settling = state == "Ended" and (self.in_flight or self.queue)
        if settling:
            state = "Armed"
        shown = {
            "probeId": self.probe_id,
            "state": state,
            "file": self.path,
            "line": self.line,
            "functions": self.functions,
            "captured": self.captured,
            "written": self.written,
            "dropped": self.dropped,
            "calls": self.calls,
            "installMs": self.install_ms,
        }
        if self.end_reason is not None and state == "Ended":
            shown["endReason"] = self.end_reason
        if self.error is not None and state == "Ended":
            shown["error"] = self.error
        return shown


def _on_line(code, line):  # pragma: no cover - see the NOTE below
    """The LINE callback: called once per armed line, then that line is switched off."""
    # NOTE: no event is generated while a sys.monitoring callback runs, so coverage
    # (with either of its cores) cannot record these lines. They are exercised end to end
    # by the agent tests that capture, fail a capture, pass on a KeyboardInterrupt and
    # count the calls of a hot line.
    probes = _locations.get((id(code), line))
    if probes:
        _fired.add(id(code))
        now = time.monotonic()
        frame = None
        for probe in probes:
            if not probe.take(now):
                continue
            taken = None
            try:
                if frame is None:
                    frame = sys._getframe(1)
                taken = capture(frame, probe.probe_id, probe.entries)
            except Exception as error:
                probe.end("Failed", "a capture failed: " + type(error).__name__)
            finally:
                probe.record(taken)
    return _M.DISABLE


def _write(base, name, text):
    temporary = os.path.join(base, ".w-" + name)
    with open(temporary, "w", encoding="ascii") as written:
        written.write(text)
    replace(temporary, os.path.join(base, name))


REPLACE_ATTEMPTS = 100


def replace(source, target):
    """os.replace that, on Windows, waits out a reader of ``target``.

    Windows refuses to replace a file another process has open, and the server reads the
    status files while the agent rewrites them: given up at once, the update would be
    lost (a probe that ended would never say so). A reader holds a file for well under a
    second, so the replace is retried for about one second before the error stands.
    """
    for attempt in range(REPLACE_ATTEMPTS):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if os.sep != "\\" or attempt == REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(0.01)


def _write_status(probe):
    probe.changed = False
    _write(probe.base, "probe-" + probe.probe_id + ".json", json.dumps(probe.status()))


def _ended(base, request, reason, error=None, install_ms=None):
    shown = {"probeId": request["probeId"], "state": "Ended", "endReason": reason, "installMs": install_ms}
    if error is not None:
        shown["error"] = error
    _write(base, "probe-" + request["probeId"] + ".json", json.dumps(shown))


def _acquire_tool():
    global _tool
    if _M is None:
        raise _Refused("this interpreter has no sys.monitoring (CPython 3.12+)")
    if _tool is not None and _M.get_tool(_tool) == TOOL_NAME:
        return _tool
    for tool in TOOL_IDS:
        if _M.get_tool(tool) is None:
            _M.use_tool_id(tool, TOOL_NAME)
            _M.register_callback(tool, _M.events.LINE, _on_line)
            _tool = tool
            return tool
    used = ", ".join(f"{tool}: {_M.get_tool(tool)}" for tool in TOOL_IDS)
    raise _Refused(f"no free sys.monitoring tool id ({used})")


def _release_tool():
    global _tool
    if _tool is None:
        return
    tool, _tool = _tool, None
    if _M.get_tool(tool) != TOOL_NAME:
        return
    _M.register_callback(tool, _M.events.LINE, None)
    if hasattr(_M, "clear_tool_id"):
        _M.clear_tool_id(tool)
    _M.free_tool_id(tool)


def _arm(probe):
    tool = _tool
    for code in probe.codes:
        entry = _codes.setdefault(id(code), [code, set()])
        entry[1].add(probe)
        _M.set_local_events(tool, code, _M.get_local_events(tool, code) | _M.events.LINE)
        key = (id(code), probe.line)
        _locations[key] = (*_locations.get(key, ()), probe)


def _disarm(probe):
    for code in probe.codes:
        key = (id(code), probe.line)
        rest = tuple(other for other in _locations.get(key, ()) if other is not probe)
        if rest:
            _locations[key] = rest
        else:
            _locations.pop(key, None)
        entry = _codes.get(id(code))
        if entry is None:
            continue
        entry[1].discard(probe)
        if not entry[1]:
            del _codes[id(code)]
            _fired.discard(id(code))
            if _tool is not None:
                _M.set_local_events(_tool, code, 0)


def _rearm(code):
    """Switches every line of one code object back on, for this tool only."""
    _M.set_local_events(_tool, code, 0)
    _M.set_local_events(_tool, code, _M.events.LINE)


def _install(base, request, entries):
    started = time.perf_counter()
    key = (base, request["probeId"])
    if key in _probes:
        return
    if os.path.exists(os.path.join(base, "stop-" + request["probeId"])):
        _ended(base, request, "Removed")
        return
    if time.time() >= request["expiresAt"]:
        _ended(base, request, "Expired")
        return
    now = time.monotonic()
    _attempts[:] = [at for at in _attempts if now - at < 60]
    if len(_attempts) >= MAX_INSTALLS_PER_MINUTE:
        _ended(base, request, "Failed", f"more than {MAX_INSTALLS_PER_MINUTE} install attempts in a minute")
        return
    _attempts.append(now)
    armed = sum(1 for probe in _probes.values() if probe.state == "Armed")
    if armed >= MAX_ARMED:
        _ended(base, request, "Failed", f"{MAX_ARMED} probes are already armed in this process")
        return
    try:
        path, line, codes = resolve(request["file"], request.get("content"), request.get("line"))
        probe = _Probe(base, request, path, line, codes, entries)
        # The tool id is taken under the same lock as the arming: the agent's thread
        # releases it under that lock once no probe is left, so it cannot be released
        # in between.
        with _lock:
            _acquire_tool()
            _arm(probe)
            _probes[key] = probe
    except _Refused as refused:
        _ended(base, request, "Failed", str(refused), _elapsed(started))
        return
    probe.install_ms = _elapsed(started)
    _write_status(probe)


def _elapsed(started):
    return round((time.perf_counter() - started) * 1000, 2)


def _pending_bytes(base):
    total = 0
    with os.scandir(base) as entries:
        for entry in entries:
            if entry.name.startswith("cap-"):
                # The server deletes the files it has collected, possibly between the
                # listing and this call: a file gone takes no room.
                with contextlib.suppress(FileNotFoundError):
                    total += entry.stat(follow_symlinks=False).st_size
    return total


def _flush(probe):
    with probe.lock:
        batch, probe.queue = probe.queue, []
    if batch:
        text = "".join(json.dumps(taken) + "\n" for taken in batch)
        try:
            room = _pending_bytes(probe.base) + len(text) <= PENDING_LIMIT
        except OSError:
            room = False
        if room:
            probe.files += 1
            _write(probe.base, f"cap-{probe.probe_id}-{probe.files:06d}.jsonl", text)
            probe.written += len(batch)
        else:
            probe.dropped += len(batch)
        probe.changed = True
    if probe.changed and os.path.isdir(probe.base):
        _write_status(probe)


def _cleanup(base):
    """Deletes a closed session's directory once nothing of it is left in this process."""
    if any(probe.base == base for probe in _probes.values()):
        return
    try:
        for name in os.listdir(base):
            os.unlink(os.path.join(base, name))
        os.rmdir(base)
    except OSError:
        pass


def _tick():
    """One pass of the agent's thread. Returns False when nothing is left to do."""
    now = time.monotonic()
    with _lock:
        probes = list(_probes.items())
    for _key, probe in probes:
        if probe.state != "Armed":
            continue
        if not os.path.isdir(probe.base) or os.path.exists(
            os.path.join(probe.base, "stop-" + probe.probe_id)
        ):
            probe.end("Removed")
        elif now >= probe.expires:
            probe.end("Expired")
    with _lock:
        for code_id, (code, members) in list(_codes.items()):
            due = any(p.state == "Armed" and (p.last is None or now - p.last >= p.interval) for p in members)
            if due and code_id in _fired:
                _fired.discard(code_id)
                _rearm(code)
    for key, probe in probes:
        try:
            _flush(probe)
        except OSError:  # the directory went away or cannot take more: nowhere to put captures
            with probe.lock:
                probe.queue = []
            probe.end(
                "Removed" if not os.path.isdir(probe.base) else "Failed", "captures could not be written"
            )
        if probe.state == "Ended" and probe.in_flight == 0:
            with _lock:
                _disarm(probe)
                del _probes[key]
            try:
                _flush(probe)
                _write_status(probe)
            except OSError:
                pass
            if os.path.exists(os.path.join(probe.base, "closed")):
                _cleanup(probe.base)
    with _lock:
        if _probes:
            return True
        _release_tool()
        return False


def _next_sleep():
    """Until the next probe becomes due, at most one tick (for removals and expiry)."""
    now = time.monotonic()
    wait = TICK_SECONDS
    with _lock:
        for probe in _probes.values():
            if probe.state == "Armed" and probe.last is not None and probe.last + probe.interval > now:
                wait = min(wait, probe.last + probe.interval - now)
    return max(wait, 0.001)


def _loop():
    global _thread
    while True:
        try:
            alive = _tick()
        except Exception as error:  # never let the thread die with probes armed
            _fail_all("the probe thread failed: " + type(error).__name__)
            alive = False
        if not alive:
            with _lock:
                if not _probes:
                    _thread = None
                    return
        time.sleep(_next_sleep())


def _fail_all(error):
    with _lock:
        for probe in _probes.values():
            probe.end("Failed", error)
            probe.queue = []
            probe.in_flight = 0
        for probe in list(_probes.values()):
            _disarm(probe)
            with contextlib.suppress(OSError):
                _write_status(probe)
        _probes.clear()
        _release_tool()


def _ensure_thread():
    global _thread
    with _lock:
        if _thread is not None:
            return
        _thread = threading.Thread(target=_loop, name="pyvoyant-probes", daemon=True)
    _thread.start()


def _after_fork_in_child():
    """A forked child starts with every probe cleared: it has no thread to end them."""
    global _thread, _lock
    # The fork may have copied the lock held by a thread that does not exist here.
    _lock = threading.Lock()
    for probe in list(_probes.values()):
        with contextlib.suppress(Exception):
            _disarm(probe)
    _probes.clear()
    _locations.clear()
    _codes.clear()
    _fired.clear()
    _thread = None
    with contextlib.suppress(Exception):
        _release_tool()


def _is_request(name):
    number = name[5:-5]
    return name.startswith("req-p") and name.endswith(".json") and number.isascii() and number.isdigit()


def _requests(base):
    """Install requests, oldest first. Taking one is a rename, so that it cannot be both
    taken here and withdrawn by the server."""
    names = [name for name in os.listdir(base) if _is_request(name)]
    names.sort(key=lambda name: int(name[5:-5]))
    for name in names:
        probe_id = name[4:-5]
        taken = os.path.join(base, "taken-" + name[4:])
        try:
            os.rename(os.path.join(base, name), taken)
        except OSError:
            continue  # withdrawn
        try:
            data = _read_regular(taken, REQUEST_LIMIT)
            if len(data) > REQUEST_LIMIT:
                raise _Refused(f"the request is larger than {REQUEST_LIMIT // 1024} KiB")
            request = json.loads(data)
            if not isinstance(request, dict) or request.get("probeId") != probe_id:
                raise _Refused("the request is not one this server wrote")
        except (OSError, ValueError, RecursionError, _Refused) as error:
            # Said back, so that the server does not wait for a probe that never comes.
            reason = str(error) if type(error) is _Refused else "the request could not be read"
            _ended(base, {"probeId": probe_id}, "Failed", reason)
            continue
        finally:
            with contextlib.suppress(OSError):
                os.unlink(taken)
        yield request


def load(base, version):
    """Entry point, run by the loader on the target's main thread."""
    global _runs, _fork_hook
    try:
        if not _fork_hook and hasattr(os, "register_at_fork"):
            os.register_at_fork(after_in_child=_after_fork_in_child)
            _fork_hook = True
        if version != VERSION:
            _write(base, "agent.json", json.dumps({"runs": _runs, "error": "another version is loaded"}))
            return
        if os.path.exists(os.path.join(base, "closed")):
            for _request in _requests(base):
                pass
            _cleanup(base)
            return
        for request in _requests(base):
            try:
                _install(base, request, tuple(request.get("redaction", ())))
            except Exception as error:
                _ended(base, request, "Failed", "the install failed: " + type(error).__name__)
        _runs += 1
        _write(base, "agent.json", json.dumps({"version": VERSION, "runs": _runs}))
        if _probes:
            _ensure_thread()
    except Exception:  # the target must never see an error of the agent
        pass
