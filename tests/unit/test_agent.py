"""The probe agent, run in this process: rendering, finding code, and real sys.monitoring probes.

In a target the agent is loaded by the injected loader and driven through files; here
the same entry point (load) is called directly, on files in a temporary directory, so
every behaviour is the real one except the injection itself (see test_probes_live.py).
"""

import _pydecimal
import collections
import contextlib
import datetime
import decimal
import enum
import gc
import io
import json
import os
import select
import signal
import struct
import sys
import threading
import time
import typing
import zoneinfo
from itertools import pairwise
from pathlib import Path

import pytest

from pyvoyant import agent

from . import probed
from .probed import Caller, line_of

ENTRIES = ("password", "secret", "token", "apikey")
needs_monitoring = pytest.mark.skipif(sys.version_info < (3, 12), reason="sys.monitoring needs CPython 3.12+")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="fork and FIFOs exist only on POSIX")


# --- rendering ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (None, "None"),
        (True, "True"),
        (42, "42"),
        (-1.5, "-1.5"),
        ("a'b", '"a\'b"'),
        (b"\x00k", "b'\\x00k'"),
        ([1, "a"], "[1, 'a']"),
        ((1,), "(1,)"),
        ((1, 2), "(1, 2)"),
        (frozenset({3}), "frozenset({3})"),
        ({"k": [1]}, "{'k': [1]}"),
        ([[[1]]], "[[[...]]]"),
        (10**2000, "+bigint"),
        (-(10**2000), "-bigint"),
    ],
)
def test_exact_built_in_types_are_shown_by_value(value, shown):
    assert agent.render(value, ENTRIES) == shown


def test_long_values_are_cut_and_marked():
    assert agent.render("x" * 300, ()) == repr("x" * 200) + agent.CUT
    assert agent.render(b"y" * 300, ()) == repr(b"y" * 200) + agent.CUT
    assert agent.render(10**250, ()) == str(10**250)[:200] + agent.CUT
    assert agent.render(list(range(15)), ()) == "[0, 1, 2, 3, 4, 5, 6, 7, 8, 9, " + agent.CUT + "]"
    assert agent.render(dict.fromkeys(range(12), 0), ()).endswith("9: 0, " + agent.CUT + "}")


UTC = datetime.UTC
CET = datetime.timezone(datetime.timedelta(hours=1), "CET")


def zone(key):
    """A ZoneInfo read from bytes, so that the machine needs no time zone database."""
    counts = struct.pack(">6l", 0, 0, 0, 0, 1, 4)  # one type of local time, four characters of names
    data = b"TZif" + bytes(16) + counts + struct.pack(">lBB", 3600, 0, 0) + b"CET\x00"
    return zoneinfo.ZoneInfo.from_file(io.BytesIO(data), key=key)


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (decimal.Decimal("0.19"), "Decimal('0.19')"),
        (decimal.Decimal("-1E+3"), "Decimal('-1E+3')"),
        (decimal.Decimal("NaN"), "Decimal('NaN')"),
        (datetime.date(2026, 12, 16), "datetime.date(2026, 12, 16)"),
        (datetime.timedelta(minutes=5), "datetime.timedelta(seconds=300)"),
        (datetime.time(8, 30), "datetime.time(8, 30)"),
        (datetime.time(8, 30, tzinfo=UTC), "datetime.time(8, 30, tzinfo=datetime.timezone.utc)"),
        (datetime.datetime(2026, 12, 16, 8, 30), "datetime.datetime(2026, 12, 16, 8, 30)"),
        (
            datetime.datetime(2026, 12, 16, 8, 30, tzinfo=UTC),
            "datetime.datetime(2026, 12, 16, 8, 30, tzinfo=datetime.timezone.utc)",
        ),
        (
            datetime.datetime(2026, 10, 25, 2, 30, fold=1, tzinfo=CET),
            "datetime.datetime(2026, 10, 25, 2, 30, fold=1, "
            "tzinfo=datetime.timezone(datetime.timedelta(seconds=3600)))",
        ),
        (
            datetime.datetime(2026, 12, 16, 8, 30, tzinfo=zone("Test/Zone")),
            "datetime.datetime(2026, 12, 16, 8, 30, tzinfo=zoneinfo.ZoneInfo(key='Test/Zone'))",
        ),
        (zone(None), "zoneinfo.ZoneInfo(key=None)"),
        ({"per_kg": decimal.Decimal("0.19")}, "{'per_kg': Decimal('0.19')}"),
        ([[datetime.date(2026, 12, 16)]], "[[datetime.date(2026, 12, 16)]]"),
    ],
)
def test_the_standard_librarys_money_and_time_types_are_shown_by_value(value, shown):
    assert agent.render(value, ENTRIES) == shown


def test_a_long_decimal_is_cut_and_marked():
    assert agent.render(decimal.Decimal("1" * 300), ()) == "Decimal('" + "1" * 191 + agent.CUT


class Recorder:
    """Counts every way the target's code could be reached while a value is rendered."""

    calls: typing.ClassVar[list[str]] = []


class Meta(type):
    def __getattribute__(cls, name):
        Recorder.calls.append(f"metaclass __getattribute__ {name}")
        return super().__getattribute__(name)


class Watched(metaclass=Meta):
    __slots__ = ("__dict__", "__private", "empty", "visible")

    def __init__(self):
        self.visible = 1
        self.__private = 2
        self.stored = [3]
        self.password = "hidden"

    def __repr__(self):
        Recorder.calls.append("__repr__")
        return "repr"

    def __getattribute__(self, name):
        Recorder.calls.append(f"__getattribute__ {name}")
        return object.__getattribute__(self, name)

    def __getattr__(self, name):
        Recorder.calls.append(f"__getattr__ {name}")
        raise AttributeError(name)

    @property
    def computed(self):
        Recorder.calls.append("property")
        return 0


class Shadowing:
    """A class whose __dict__ is a property: the instance dictionary is not read through it."""

    @property
    def __dict__(self):
        Recorder.calls.append("__dict__ property")
        return {"fake": 1}


class Listish(list):
    def __repr__(self):
        Recorder.calls.append("list subclass __repr__")
        return "repr"

    def __iter__(self):
        Recorder.calls.append("list subclass __iter__")
        return iter([])


def test_other_objects_show_their_stored_attributes_without_running_their_code():
    Recorder.calls = []
    watched = Watched()
    Recorder.calls = []
    shown = agent.render(watched, ENTRIES)
    assert Recorder.calls == []
    assert shown.startswith("<Watched ")
    assert "stored=[3]" in shown and "password=<redacted>" in shown
    assert "visible=1" in shown and "__private=2" in shown
    assert "empty" not in shown and "computed" not in shown
    assert agent.render(Shadowing(), ()) == "<Shadowing>"
    sub = Listish([1, 2])
    sub.note = "kept"
    assert (
        agent.render(sub, ()) == "<Listish [1, 2] note='kept'>"
    )  # read as a list, not through its own methods
    assert Recorder.calls == []


Pair = collections.namedtuple("Pair", "base quote")


class Login(typing.NamedTuple):
    user: str
    password: str


class Lookup(dict):
    """A dict whose every way of being read is the target's code."""

    def items(self):
        Recorder.calls.append("dict subclass items")
        return [].__iter__()

    def __iter__(self):
        Recorder.calls.append("dict subclass __iter__")
        return [].__iter__()

    def __getitem__(self, key):
        Recorder.calls.append("dict subclass __getitem__")
        return 0

    def __missing__(self, key):
        Recorder.calls.append("dict subclass __missing__")
        return 0

    def __repr__(self):
        Recorder.calls.append("dict subclass __repr__")
        return "repr"


class Point(tuple):
    _fields = ("x", "y")

    def __iter__(self):
        Recorder.calls.append("tuple subclass __iter__")
        return [].__iter__()

    def __len__(self):
        Recorder.calls.append("tuple subclass __len__")
        return 0

    def __getitem__(self, index):
        Recorder.calls.append("tuple subclass __getitem__")
        return 0


class Members(frozenset):
    def __iter__(self):
        Recorder.calls.append("frozenset subclass __iter__")
        return [].__iter__()


class Queue(collections.deque):
    def __iter__(self):
        Recorder.calls.append("deque subclass __iter__")
        return [].__iter__()


def moved():
    ordered = collections.OrderedDict(a=1, b=2)
    ordered.move_to_end("a")
    return ordered


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (Pair("EUR", "SEK"), "<Pair base='EUR', quote='SEK'>"),
        (Login("ada", "hidden"), "<Login user='ada', password=<redacted>>"),
        (collections.defaultdict(int, {"a": 1}), "<defaultdict {'a': 1}>"),
        (collections.Counter("aab"), "<Counter {'a': 2, 'b': 1}>"),
        # In the order the dict itself stores, which move_to_end does not change.
        (moved(), "<OrderedDict {'a': 1, 'b': 2}>"),
        (collections.defaultdict(int, {"token": 1}), "<defaultdict {'token': <redacted>}>"),
        (collections.deque([1, "x"], maxlen=5), "deque([1, 'x'])"),
        (collections.deque(), "deque([])"),
        (collections.deque(range(12)), "deque([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, " + agent.CUT + "])"),
        ([[collections.deque([1])]], "[[deque([...])]]"),
        ([[collections.Counter("a")]], "[[<Counter>]]"),
        (
            {"by_lane": collections.defaultdict(list, {"GOT-HAM": [1]})},
            "{'by_lane': <defaultdict {'GOT-HAM': [...]}>}",
        ),
        (type("Many", (tuple,), {"_fields": tuple(f"f{n}" for n in range(12))})(range(12)), None),
        (type("Short", (tuple,), {"_fields": ("only",)})((1, 2)), "<Short (1, 2)>"),  # names that do not fit
        (type("Odd", (tuple,), {"_fields": ("a", 2)})((1, 2)), "<Odd (1, 2)>"),  # a name that is no str
        (type("Single", (tuple,), {})((1,)), "<Single (1,)>"),
    ],
)
def test_a_subclass_of_a_built_in_container_and_a_deque_show_what_they_hold(value, shown):
    if shown is None:
        shown = "<Many " + ", ".join(f"f{n}={n}" for n in range(10)) + ", " + agent.CUT + ">"
    assert agent.render(value, ENTRIES) == shown


def test_what_a_container_subclass_holds_is_read_without_running_its_code():
    lookup = Lookup(a=1)
    lookup.note = "kept"
    Recorder.calls = []
    assert agent.render(lookup, ()) == "<Lookup {'a': 1} note='kept'>"
    assert agent.render(Point((1, 2)), ()) == "<Point x=1, y=2>"
    assert agent.render(Members({1}), ()) == "<Members frozenset({1})>"
    assert agent.render(Queue([1]), ()) == "<Queue>"  # a subclass of deque is any other object
    assert Recorder.calls == []


class Money(decimal.Decimal):
    def __repr__(self):
        Recorder.calls.append("Decimal subclass __repr__")
        return "repr"

    __str__ = __repr__


class Stamp(datetime.datetime):
    def __repr__(self):
        Recorder.calls.append("datetime subclass __repr__")
        return "repr"

    __str__ = __repr__


class Label(str):
    def __repr__(self):
        Recorder.calls.append("str subclass __repr__")
        return "repr"


class OwnZone(datetime.tzinfo):
    """A time zone written in Python, as pytz and dateutil have: every method is the target's code."""

    def __init__(self):
        self.label = "kept"

    def utcoffset(self, when):
        Recorder.calls.append("tzinfo utcoffset")
        return datetime.timedelta(0)

    def tzname(self, when):
        Recorder.calls.append("tzinfo tzname")
        return "own"

    def dst(self, when):
        Recorder.calls.append("tzinfo dst")
        return None

    def __repr__(self):
        Recorder.calls.append("tzinfo __repr__")
        return "repr"

    __str__ = __repr__


def test_money_and_time_values_are_shown_without_running_the_targets_code():
    own = OwnZone()
    named = datetime.timezone(datetime.timedelta(hours=1), Label("CET"))
    Recorder.calls = []
    assert (
        agent.render(datetime.datetime(2026, 12, 16, 8, 30, tzinfo=own), ())
        == "datetime.datetime(2026, 12, 16, 8, 30, tzinfo=<OwnZone label='kept'>)"
    )
    assert (
        agent.render(datetime.time(8, 30, tzinfo=own), ())
        == "datetime.time(8, 30, tzinfo=<OwnZone label='kept'>)"
    )
    assert agent.render(named, ()) == "datetime.timezone(datetime.timedelta(seconds=3600))"
    assert agent.render(Money("1.5"), ()) == "<Money>"  # a subclass is any other object
    assert agent.render(Stamp(2026, 12, 16), ()) == "<Stamp>"
    assert Recorder.calls == []


def test_a_class_that_only_takes_a_standard_name_is_any_other_object():
    calls = []

    def shown(self):
        calls.append("__repr__ of a class named like the standard one")
        return "repr"

    impostor = type("Decimal", (), {"__module__": "decimal", "__repr__": shown})
    borrowed = type("Decimal", (), {"__module__": "decimal", "__repr__": int.__repr__})
    # type() takes __module__ from the caller's globals: with none there, the class has no module at all.
    nameless = eval("type('date', (), {})", {})
    numbered = type("date", (), {"__module__": 7, "__repr__": shown})
    duration = type("timedelta", (), {"__module__": "datetime", "__repr__": shown})
    zone_like = type("ZoneInfo", (), {"__module__": "zoneinfo", "key": "Test/Zone", "__repr__": shown})
    assert agent.render(impostor(), ()) == "<Decimal>"
    assert agent.render(borrowed(), ()) == "<Decimal>"
    assert agent.render(nameless(), ()) == "<date>"
    assert agent.render(numbered(), ()) == "<date>"
    assert agent.render(duration(), ()) == "<timedelta>"
    assert agent.render(zone_like(), ()) == "<ZoneInfo>"
    # The module's base class for time zones is none of the types shown by value.
    assert agent.render(datetime.tzinfo(), ()) == "<tzinfo>"
    # The module's own fallback written in Python: its fields are shown, its methods are not run.
    assert (
        agent.render(_pydecimal.Decimal("0.19"), ())
        == "<Decimal _exp=-2, _int='19', _sign=0, _is_special=False>"
    )
    assert calls == []


def test_showing_a_decimal_gives_the_thread_its_decimal_context_as_its_first_decimal_operation_would():
    """The one effect of rendering that the contract names; it fails when a CPython release removes it."""
    precisions = []

    def first_use(render_before):
        if render_before:
            agent.render(decimal.Decimal("1.5"), ())
        decimal.DefaultContext.prec = default + 5  # a new thread's context is a copy of this one
        precisions.append(decimal.getcontext().prec)

    default = decimal.DefaultContext.prec
    try:
        for render_before in (False, True):
            thread = threading.Thread(target=first_use, args=(render_before,))
            thread.start()
            thread.join()
            decimal.DefaultContext.prec = default
    finally:
        decimal.DefaultContext.prec = default
    assert precisions == [default + 5, default]


def test_a_types_own_hash_and_equality_are_never_run():
    calls = []

    class Meta(type):
        def __hash__(cls):
            calls.append("metaclass __hash__")
            return 1

        def __eq__(cls, other):
            calls.append("metaclass __eq__")
            return False

    class Thing(metaclass=Meta):
        pass

    class Sneaky(str):
        """A namespace key that compares itself with every name looked up next to it."""

        def __hash__(self):
            return hash("__dict__")

        def __eq__(self, other):
            calls.append("key __eq__")
            return str.__eq__(self, other)

    keyed = type("Keyed", (), {Sneaky("x"): 1})()
    keyed.kept = 1
    holder = type("Holder", (), {"__slots__": ()})
    holder.__slots__ = Thing()  # a __slots__ whose type compares itself
    shown = f"<{Thing.__qualname__}>"
    calls.clear()
    assert agent.render(Thing(), ()) == shown
    assert agent.render([Thing()], ()) == f"[{shown}]"
    assert agent.render(keyed, ()) == "<Keyed kept=1>"
    assert agent.render(holder(), ()) == "<Holder>"
    assert calls == []


def test_odd_but_legal_classes_show_what_they_really_store():
    one_slot = type("OneSlot", (), {"__slots__": "token"})()  # a str names a single slot
    one_slot.token = "t"
    assert agent.render(one_slot, ENTRIES) == "<OneSlot token=<redacted>>"
    loose = type("Loose", (), {})()
    loose.__dict__[1] = "a key that is no attribute name"
    loose.kept = 2
    assert agent.render(loose, ()) == "<Loose kept=2>"
    replaced = type("Replaced", (), {"__slots__": ("a", "b")})
    instance = replaced()
    instance.a, instance.b = 1, 2
    replaced.a = "the class attribute now hides the slot"  # no longer the slot's descriptor
    assert agent.render(instance, ()) == "<Replaced b=2>"


def test_nesting_stops_at_two_levels_and_names_are_redacted_at_every_level():
    order = probed.Order(7, "acme")
    assert agent.render(order, ENTRIES) == "<Order order_id=7, customer='acme', api_key=<redacted>>"
    assert agent.render([order], ENTRIES) == "[<Order order_id=7, customer='acme', api_key=<redacted>>]"
    assert agent.render([[order]], ENTRIES) == "[[<Order>]]"
    assert (
        agent.render({"Secret_Key": 1, "n": {"token": 2}}, ENTRIES)
        == "{'Secret_Key': <redacted>, 'n': {'token': <redacted>}}"
    )
    many = type("Many", (), {})()
    for number in range(12):
        setattr(many, f"a{number}", number)
    assert agent.render(many, ()).endswith("a9=9, " + agent.CUT + ">")


class Header(enum.StrEnum):
    AUTHORIZATION = "Authorization"

    def __str__(self):
        Recorder.calls.append("enum __str__")
        return "harmless"


class Name(str):
    __slots__ = ()

    def __str__(self):
        Recorder.calls.append("str subclass __str__")
        return "harmless"

    lower = replace = __str__


class RawName(bytes):
    def decode(self, *_):
        Recorder.calls.append("bytes subclass decode")
        return "harmless"


@pytest.mark.parametrize(
    "key", [b"authorization", b"\xffAuthorization", Header.AUTHORIZATION, Name("password"), RawName(b"token")]
)
def test_a_key_is_redacted_whatever_kind_of_text_it_is_without_running_its_code(key):
    Recorder.calls = []
    shown = agent.render({key: "hidden"}, (*ENTRIES, "authorization"))
    assert shown.endswith(": <redacted>}")
    assert Recorder.calls == []


def test_a_key_that_is_no_text_or_not_on_the_list_is_not_redacted():
    assert agent.render({b"accept": 1, 5: 2, ("token",): 3}, ENTRIES) == "{b'accept': 1, 5: 2, ('token',): 3}"


def test_a_frames_variables_mark_arguments_and_are_bounded():
    def frame_of(first, *rest, keyword=None, **options):
        local = {"password": "x"}
        api_token = "y"
        return agent.variables(sys._getframe(), ENTRIES), local, api_token

    (shown, truncated), _, _ = frame_of(1, 2, keyword=3, extra=4)
    by_name = {v["name"]: v for v in shown}
    assert {name for name, v in by_name.items() if v.get("argument")} == {
        "first",
        "rest",
        "keyword",
        "options",
    }
    assert by_name["api_token"]["value"] == agent.REDACTED
    assert by_name["local"]["value"] == "{'password': <redacted>}"
    assert not truncated
    namespace: dict = {}
    body = "".join(f"    v{n} = {n}\n" for n in range(60))
    exec(f"def wide():\n{body}    return __import__('sys')._getframe()\n", namespace)
    shown, truncated = agent.variables(namespace["wide"](), ())
    assert len(shown) == agent.MAX_VARIABLES and truncated
    assert agent.capture(namespace["wide"](), "p1", ())["localsTruncated"] is True
    module = {1: "not a name", "capture": agent.capture}  # a module's variables are a plain dict
    exec("import sys\ntaken = capture(sys._getframe(), 'p1', ())", module)
    assert [v["name"] for v in module["taken"]["locals"]] == ["capture", "__builtins__", "sys"]


def test_a_value_too_long_as_a_whole_is_cut():
    def frame_of():
        rows = [["x" * 200] * 10] * 10
        return agent.variables(sys._getframe(), ()) if rows else None

    ((variable,), _) = frame_of()
    assert len(variable["value"]) == agent.MAX_VALUE + len(agent.CUT)


def test_a_capture_holds_the_stack_innermost_first_and_the_thread():
    def inner():
        return agent.capture(sys._getframe(), "p1", ())

    taken = []
    thread = threading.Thread(target=lambda: taken.append(inner()), name="worker-7")
    thread.start()
    thread.join()
    (capture,) = taken
    assert capture["probeId"] == "p1" and capture["threadName"] == "worker-7"
    assert capture["function"] == "inner" and capture["file"] == __file__
    assert [frame["function"] for frame in capture["stack"][:2]] == ["inner", "<lambda>"]
    assert isinstance(capture["osThreadId"], int) and capture["osThreadId"] != threading.get_native_id()
    assert len(capture["stack"]) <= agent.MAX_STACK
    assert agent.capture(sys._getframe(), "p1", ())["threadName"] == threading.current_thread().name


def test_a_thread_not_started_by_threading_has_no_name():
    import _thread

    taken = []
    done = threading.Event()

    def run():
        taken.append(agent.capture(sys._getframe(), "p1", ()))
        done.set()

    _thread.start_new_thread(run, ())
    assert done.wait(5)
    assert "threadName" not in taken[0]


# --- finding the code -----------------------------------------------------------------

SOURCE = """\
def first(n):
    total = n + 1
    return total


def second(n):
    n = n * 1
    total = n + 1
    return total


def outer():
    def inner():
        return 5
    return inner
"""


@pytest.fixture
def loaded(tmp_path):
    """Two files with the same content, loaded as code of this process."""
    namespaces = {}
    for folder in ("orders", "reorders"):
        path = tmp_path / "srv" / folder / "api.py"
        path.parent.mkdir(parents=True)
        path.write_text(SOURCE, encoding="utf-8")
        namespace: dict = {}
        exec(compile(SOURCE, str(path), "exec"), namespace)
        namespaces[folder] = (str(path), namespace)
    yield namespaces
    for _path, namespace in namespaces.values():
        namespace.clear()  # the functions hold their namespace: break the cycle
    gc.collect()


def test_a_suffix_matches_whole_path_components_only(loaded):
    path, _ = loaded["orders"]
    found, line, codes = agent.resolve("orders/api.py", None, 2)
    assert (found, line, [code.co_name for code in codes]) == (path, 2, ["first"])
    assert agent.resolve(path, None, 8)[2][0].co_name == "second"  # the full path, as the target sees it
    with pytest.raises(agent._Refused, match="matches several loaded files"):
        agent.resolve("api.py", None, 2)


@pytest.mark.parametrize(
    ("path", "wanted", "matches"),
    [
        (r"C:\App\srv\orders\api.py", "orders/api.py", True),
        (r"C:\App\srv\orders\api.py", r"orders\API.py", True),  # either separator, any case
        (r"C:\App\srv\orders\api.py", "c:/app/srv/orders/api.py", True),  # absolute, from a drive
        (r"C:\App\srv\orders\api.py", "D:/App/srv/orders/api.py", False),
        (r"C:\App\srv\reorders\api.py", "orders/api.py", False),  # whole components only
        (r"\\host\share\api.py", "//HOST/share/api.py", True),  # absolute, from a share
        (r"C:\App\api.py", "//host/share/api.py", False),
    ],
)
def test_on_windows_a_file_is_named_with_either_separator_and_any_case(path, wanted, matches):
    assert agent._matches(path, wanted, windows=True) is matches
    assert agent._base_name(path, windows=True) == agent._base_name(wanted, windows=True) or not matches


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to replace an open file")
def test_on_windows_a_status_file_being_read_is_replaced_once_the_reader_lets_go(tmp_path):
    target, source = tmp_path / "probe-p1.json", tmp_path / ".w-probe-p1.json"
    target.write_text("old", encoding="ascii")
    source.write_text("new", encoding="ascii")
    reader = open(target, "rb")  # noqa: SIM115 - as the server reads it; a timer closes it below
    try:
        with pytest.raises(PermissionError):
            os.replace(source, target)  # what the agent did before: the update was lost
    finally:
        threading.Timer(0.2, reader.close).start()
    agent.replace(str(source), str(target))
    assert target.read_text(encoding="ascii") == "new"


def test_off_windows_a_backslash_is_part_of_a_file_name():
    assert not agent._matches("/srv/orders/api.py", r"orders\api.py", windows=False)
    assert agent._base_name(r"/srv/odd\name.py", windows=False) == r"odd\name.py"


def test_content_picks_the_line_and_line_only_chooses_among_matches(loaded):
    assert agent.resolve("orders/api.py", "  return inner ", None)[1] == 15
    with pytest.raises(agent._Refused, match=r"several lines .*\(2, 8\): pass line"):
        agent.resolve("orders/api.py", "total = n + 1", None)
    assert agent.resolve("orders/api.py", "total = n + 1", 6)[1] == 8
    assert agent.resolve("orders/api.py", "total = n + 1", 1)[1] == 2
    with pytest.raises(agent._Refused, match="several lines"):
        agent.resolve("orders/api.py", "total = n + 1", 5)  # as far from both
    with pytest.raises(agent._Refused, match=r"no line of .* is exactly"):
        agent.resolve("orders/api.py", "total = n + 2", None)


def test_nested_code_is_found_before_it_ever_ran(loaded):
    _, line, codes = agent.resolve("orders/api.py", "return 5", None)
    assert (line, [code.co_name for code in codes]) == (14, ["inner"])


def test_lines_without_an_event_are_refused_with_candidates(loaded):
    with pytest.raises(agent._Refused, match="starts a function"):
        agent.resolve("orders/api.py", None, 1)
    outer = loaded["orders"][1]["outer"].__code__
    assert agent.fires(outer, 13)  # the enclosing function runs the def, once per call
    with pytest.raises(agent._Refused, match="starts a function"):
        agent.resolve("orders/api.py", None, 13)  # but the def line of inner is still refused
    with pytest.raises(agent._Refused, match="lines with code nearby: 2, 3, 6, 7, 8"):
        agent.resolve("orders/api.py", None, 5)
    with pytest.raises(agent._Refused, match=r"no loaded function comes from .*loaded files with that name"):
        agent.resolve("billing/api.py", None, 2)
    with pytest.raises(agent._Refused, match=r"matching nowhere/x\.py$"):
        agent.resolve("nowhere/x.py", None, 2)


def test_a_file_gone_from_disk_cannot_be_matched_by_content(loaded):
    path, _ = loaded["orders"]
    os.unlink(path)
    with pytest.raises(agent._Refused, match="could not be read by the target"):
        agent.resolve("orders/api.py", "return total", None)


def test_a_source_file_too_large_is_not_read_to_match_content(tmp_path):
    path = tmp_path / "srv" / "huge.py"
    path.parent.mkdir()
    source = "def big():\n    return 1\n"
    path.write_bytes(source.encode() + b"#" * agent.SOURCE_LIMIT)
    namespace: dict = {}
    exec(compile(source, str(path), "exec"), namespace)
    try:
        with pytest.raises(agent._Refused, match=r"huge\.py is larger than 16 MiB$"):
            agent.resolve("srv/huge.py", "return 1", None)
        assert agent.resolve("srv/huge.py", None, 2)[1] == 2  # by line it is not read at all
    finally:
        namespace.clear()
        gc.collect()


@posix_only
def test_a_code_file_that_is_not_a_regular_file_is_refused_without_blocking(tmp_path):
    fifo = tmp_path / "pipe.py"
    os.mkfifo(fifo)  # nobody writes to it: reading it the usual way would block the main thread
    namespace: dict = {}
    exec(compile("def piped():\n    return 1\n", str(fifo), "exec"), namespace)
    outcome = []
    worker = threading.Thread(target=lambda: outcome.append(_refusal("pipe.py", "return 1")), daemon=True)
    worker.start()
    worker.join(5)
    namespace.clear()
    gc.collect()
    assert not worker.is_alive(), "matching the content blocked on the FIFO"
    assert outcome == [f"{fifo} is not a regular file"]


def _refusal(file, content):
    try:
        agent.resolve(file, content, None)
    except agent._Refused as refused:
        return str(refused)
    return None


def test_the_header_of_a_function_never_fires():
    code = probed.header.__code__
    assert not agent.fires(code, line_of("DEF_LINE"))
    assert agent.fires(code, line_of("DEF_LINE") + 1)
    namespace: dict = {}
    # A generator's prologue makes the generator before its RESUME, a closure copies its
    # free variables: the def line still produces no event, the body does.
    exec("def outer(n):\n    def gen():\n        yield n\n    return gen\n", namespace)
    generator = namespace["outer"](1).__code__
    assert generator.co_code[0] != generator.co_code[agent._resume_offset(generator)]
    assert not agent.fires(generator, 2) and agent.fires(generator, 3)


def a_probe(**fields) -> agent._Probe:
    request = {"probeId": "p1", "intervalMs": 100, "maxCaptures": 2, "expiresAt": time.time() + 60}
    return agent._Probe("/nowhere", {**request, **fields}, "/srv/api.py", 2, [], ())


def test_a_call_captures_only_outside_the_interval_and_never_waits_for_the_lock():
    probe = a_probe()
    now = time.monotonic()
    assert probe.take(now)
    assert not probe.take(now + 0.05)  # within the interval
    with probe.lock:  # another thread is deciding: skip this call, do not block the target
        assert not probe.take(now + 1)
    assert probe.take(now + 0.2)
    assert (probe.state, probe.end_reason, probe.captured) == ("Ended", "MaxCaptures", 2)
    assert not probe.take(now + 5)
    assert probe.calls == 4 and probe.in_flight == 2  # the skipped call was not even counted
    probe.end("Removed")  # a removal after the end keeps the first reason
    assert probe.end_reason == "MaxCaptures"
    probe.record({"seq": 1})
    probe.record(None)  # a capture that failed
    assert (probe.queue, probe.in_flight) == ([{"seq": 1}], 0)


def test_captures_with_nowhere_to_go_are_dropped_and_counted():
    probe = a_probe()  # its directory does not exist
    probe.queue = [{"seq": 1}, {"seq": 2}]
    agent._flush(probe)
    assert (probe.written, probe.dropped, probe.queue) == (0, 2, [])


def test_a_call_after_the_expiry_ends_the_probe_instead_of_capturing():
    probe = a_probe(expiresAt=time.time() - 1)
    assert not probe.take(time.monotonic())
    assert (probe.state, probe.end_reason, probe.captured) == ("Ended", "Expired", 0)


# --- probes, end to end in this process ----------------------------------------------


def write_request(base: Path, probe_id: str, **fields) -> None:
    request = {
        "probeId": probe_id,
        "file": probed.__file__,
        "content": None,
        "line": line_of("PROBED_LINE"),
        "maxCaptures": 20,
        "intervalMs": 100,
        "expiresAt": time.time() + 60,
        "redaction": list(ENTRIES),
        **fields,
    }
    (base / f"req-{probe_id}.json").write_text(json.dumps(request), encoding="utf-8")


def read_text(path: Path) -> str:
    """The file's text. On Windows a read that meets the agent replacing the file is refused
    for a moment; the server's reader then looks again later (exchange.FolderExchange.read),
    and so does this one."""
    for _ in range(100):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:
            time.sleep(0.01)
    return path.read_text(encoding="utf-8")


def status(base: Path, probe_id: str) -> dict:
    return json.loads(read_text(base / f"probe-{probe_id}.json"))


def captures(base: Path, probe_id: str) -> list[dict]:
    rows = []
    for path in sorted(base.glob(f"cap-{probe_id}-*.jsonl")):
        rows += [json.loads(row) for row in read_text(path).splitlines()]
    return rows


def remove_tree(base: Path) -> bool:
    """Deletes the directory under the agent's feet; False when it wrote in between."""
    try:
        for path in base.iterdir():
            path.unlink()
        base.rmdir()
    except OSError:
        return False
    return True


def until(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        time.sleep(0.02)


@pytest.fixture
def base(tmp_path):
    """A session directory, and afterwards: every probe gone and the tool id released."""
    directory = tmp_path / "session"
    directory.mkdir()
    agent._attempts.clear()
    yield directory
    for probe in list(agent._probes.values()):
        probe.end("Removed")
    until(lambda: agent._thread is None and not agent._probes)
    assert agent._tool is None and not agent._codes and not agent._locations
    if sys.version_info >= (3, 12):
        assert sys.monitoring.get_tool(4) is None and sys.monitoring.get_tool(3) is None


@needs_monitoring
def test_a_probe_captures_before_its_line_runs_and_ends_at_max_captures(base):
    write_request(base, "p1", maxCaptures=3, intervalMs=100)
    agent.load(str(base), agent.VERSION)
    armed = status(base, "p1")
    assert armed["state"] == "Armed" and armed["functions"] == ["handle"] and armed["installMs"] >= 0
    assert not list(base.glob("req-*")) and not list(base.glob("taken-*"))
    with Caller(probed.handle, 21, "acme"):
        until(lambda: status(base, "p1")["state"] == "Ended")
    final = status(base, "p1")
    assert (final["endReason"], final["captured"], final["written"]) == ("MaxCaptures", 3, 3)
    taken = captures(base, "p1")
    assert len(taken) == 3
    first = taken[0]
    values = {v["name"]: v["value"] for v in first["locals"]}
    assert "total" not in values  # captured just before the line assigns it
    assert values["order_id"] == "21" and values["customer"] == "'acme'"
    assert values["api_token"] == agent.REDACTED
    assert values["order"] == "<Order order_id=21, customer='acme', api_key=<redacted>>"
    assert values["items"] == "[21, " + repr("x" * 200) + agent.CUT + ", {'password': <redacted>, 'n': 1}]"
    assert {v["name"] for v in first["locals"] if v.get("argument")} == {"order_id", "customer"}
    assert first["stack"][0] == {
        "function": "handle",
        "file": probed.__file__,
        "line": line_of("PROBED_LINE"),
    }
    assert first["threadName"] == "probed-caller"
    times = [capture["time"] for capture in taken]
    assert all(later - earlier >= 0.099 for earlier, later in pairwise(times))


def test_a_probe_is_shown_ended_only_once_its_last_capture_is_written(tmp_path):
    request = {"probeId": "p1", "intervalMs": 100, "maxCaptures": 1, "expiresAt": time.time() + 60}
    probe = agent._Probe(str(tmp_path), request, "service.py", 7, [], None)
    assert probe.take(time.monotonic())  # the last capture allowed: the probe ends here
    assert probe.state == "Ended"
    # Another thread is still taking that capture: the server must not see the end yet,
    # or it would tell its client that nothing more will arrive, one capture short.
    agent._flush(probe)
    shown = status(tmp_path, "p1")
    assert shown["state"] == "Armed" and "endReason" not in shown
    probe.record({"probeId": "p1", "seq": 1})
    assert probe.status()["state"] == "Armed"  # recorded, not yet written
    agent._flush(probe)
    shown = status(tmp_path, "p1")
    assert (shown["state"], shown["endReason"], shown["captured"], shown["written"]) == (
        "Ended",
        "MaxCaptures",
        1,
        1,
    )
    assert len(captures(tmp_path, "p1")) == 1


def test_a_capture_file_collected_while_the_agent_counts_the_room_left_costs_no_capture(
    tmp_path, monkeypatch
):
    request = {"probeId": "p1", "intervalMs": 100, "maxCaptures": 5, "expiresAt": time.time() + 60}
    probe = agent._Probe(str(tmp_path), request, "service.py", 7, [], None)
    (tmp_path / "cap-p1-000001.jsonl").write_text("{}\n", encoding="utf-8")
    listing = os.scandir

    @contextlib.contextmanager
    def collected_meanwhile(path):
        with listing(path) as entries:
            found = list(entries)
        (tmp_path / "cap-p1-000001.jsonl").unlink()  # the server collects it now
        yield iter(found)

    monkeypatch.setattr(agent.os, "scandir", collected_meanwhile)
    assert probe.take(time.monotonic())
    probe.record({"probeId": "p1", "seq": 1})
    agent._flush(probe)
    shown = status(tmp_path, "p1")
    assert (shown["captured"], shown["written"], shown["dropped"]) == (1, 1, 0)


@needs_monitoring
def test_on_a_hot_line_the_callback_runs_about_once_per_capture(base):
    write_request(
        base, "p1", file="unit/probed.py", line=line_of("HOT_LINE"), intervalMs=100, maxCaptures=1000
    )
    began = time.monotonic()
    agent.load(str(base), agent.VERSION)
    with Caller(probed.hot, 100_000, pause=0) as caller:
        until(lambda: any(probe.captured >= 3 for probe in agent._probes.values()), 30)
    elapsed = time.monotonic() - began
    probe = next(iter(agent._probes.values()))
    passes = caller.calls * 100_000
    assert passes > 100 * probe.calls
    # Never more than one capture per interval, which is the contract. Fewer is allowed: a
    # re-arm waits for the agent's thread, which waits for the GIL while another thread
    # runs Python (on Windows each wait costs about one 15.6 ms timer tick).
    assert probe.captured <= elapsed / 0.1 + 1, (probe.captured, elapsed)
    # The probed line calls back once after each re-arm, not once per pass.
    assert probe.calls <= 2 * probe.captured + 2, (probe.calls, probe.captured)


@needs_monitoring
def test_removal_expiry_and_the_release_of_the_tool_happen_on_the_agents_thread(base):
    write_request(base, "p1")
    write_request(base, "p2", expiresAt=time.time() + 0.3)
    agent.load(str(base), agent.VERSION)
    tool = agent._tool
    assert sys.monitoring.get_tool(tool) == agent.TOOL_NAME
    (base / "stop-p1").write_text("", encoding="utf-8")
    until(lambda: status(base, "p1")["state"] == "Ended" and status(base, "p2")["state"] == "Ended")
    assert status(base, "p1")["endReason"] == "Removed"
    assert status(base, "p2")["endReason"] == "Expired"
    until(lambda: agent._thread is None)
    assert sys.monitoring.get_tool(tool) is None  # released without the main thread


@needs_monitoring
def test_requests_that_cannot_be_installed_end_with_the_reason(base):
    write_request(base, "p1", expiresAt=time.time() - 1)
    write_request(base, "p2", line=1)
    write_request(base, "p3", redaction=5)
    (base / "stop-p4").write_text("", encoding="utf-8")
    write_request(base, "p4")
    (base / "req-p5.json").write_text("not json", encoding="utf-8")
    (base / "req-p6.json").write_text("[1]", encoding="utf-8")
    write_request(base, "p7", content="x" * agent.REQUEST_LIMIT)
    (base / "req-p8.json").mkdir()  # planted by the target's user: must not stop the others
    write_request(base, "p9", probeId="p1")  # not the probe its name says
    agent.load(str(base), agent.VERSION)
    # Every request is answered, so that the server never waits for one that cannot come.
    assert status(base, "p5")["error"] == status(base, "p8")["error"] == "the request could not be read"
    assert (
        status(base, "p6")["error"]
        == status(base, "p9")["error"]
        == "the request is not one this server wrote"
    )
    assert status(base, "p7")["error"] == "the request is larger than 256 KiB"
    assert not list(base.glob("req-*"))
    assert [path.name for path in base.glob("taken-*")] == ["taken-p8.json"]  # the directory, left
    assert (status(base, "p1")["endReason"], status(base, "p4")["endReason"]) == ("Expired", "Removed")
    assert (
        status(base, "p2")["endReason"] == "Failed"
        and "lines with code nearby" in status(base, "p2")["error"]
    )
    assert status(base, "p3")["error"] == "the install failed: TypeError"
    assert json.loads((base / "agent.json").read_text(encoding="utf-8"))["runs"] >= 1
    assert not agent._probes


@needs_monitoring
def test_at_most_eight_probes_and_ten_attempts_a_minute(base):
    for number in range(1, 10):
        write_request(base, f"p{number}")
    agent.load(str(base), agent.VERSION)
    assert [status(base, f"p{n}")["state"] for n in range(1, 10)] == ["Armed"] * 8 + ["Ended"]
    assert "8 probes are already armed" in status(base, "p9")["error"]
    for number in (10, 11):
        write_request(base, f"p{number}")
    agent.load(str(base), agent.VERSION)
    assert status(base, "p10")["state"] == "Ended" and "8 probes" in status(base, "p10")["error"]
    assert "more than 10 install attempts" in status(base, "p11")["error"]


@needs_monitoring
def test_no_free_tool_id_fails_the_probe(base):
    for tool in agent.TOOL_IDS:
        sys.monitoring.use_tool_id(tool, "someone else")
    try:
        write_request(base, "p1")
        agent.load(str(base), agent.VERSION)
    finally:
        for tool in agent.TOOL_IDS:
            sys.monitoring.free_tool_id(tool)
    assert "no free sys.monitoring tool id (4: someone else, 3: someone else)" in status(base, "p1")["error"]


@needs_monitoring
def test_an_error_while_capturing_fails_the_probe_and_never_reaches_the_target(base, monkeypatch):
    write_request(base, "p1")
    agent.load(str(base), agent.VERSION)

    def broken(*_):
        raise ValueError("boom")

    monkeypatch.setattr(agent, "capture", broken)
    assert probed.handle(1, "a")[0] == 2
    until(lambda: status(base, "p1")["state"] == "Ended")
    assert (status(base, "p1")["endReason"], status(base, "p1")["error"]) == (
        "Failed",
        "a capture failed: ValueError",
    )


@needs_monitoring
def test_an_interrupt_during_a_capture_is_passed_on(base, monkeypatch):
    write_request(base, "p1")
    agent.load(str(base), agent.VERSION)

    def interrupted(*_):
        raise KeyboardInterrupt

    monkeypatch.setattr(agent, "capture", interrupted)
    with pytest.raises(KeyboardInterrupt):
        probed.handle(1, "a")


@needs_monitoring
def test_a_failure_of_the_agents_thread_ends_every_probe(base, monkeypatch):
    write_request(base, "p1")

    def broken(_probe):
        raise RuntimeError("boom")

    monkeypatch.setattr(agent, "_flush", broken)
    agent.load(str(base), agent.VERSION)
    until(lambda: agent._thread is None)
    shown = status(base, "p1")
    assert (shown["endReason"], shown["error"]) == ("Failed", "the probe thread failed: RuntimeError")


@needs_monitoring
def test_a_directory_that_disappears_ends_its_probes(base):
    write_request(base, "p1")
    agent.load(str(base), agent.VERSION)
    until(lambda: remove_tree(base))
    until(lambda: not agent._probes)


@needs_monitoring
def test_a_closed_session_is_cleaned_up_by_the_agent(base):
    write_request(base, "p1")
    write_request(base, "p2")
    agent.load(str(base), agent.VERSION)
    (base / "closed").write_text("", encoding="utf-8")
    (base / "stop-p1").write_text("", encoding="utf-8")
    until(lambda: (status(base, "p1").get("endReason"), len(agent._probes)) == ("Removed", 1))
    assert (base / "probe-p2.json").exists()  # kept while a probe of the session is still armed
    (base / "stop-p2").write_text("", encoding="utf-8")
    until(lambda: not base.exists())
    base.mkdir()  # a loader that runs after the close finds the marker and leaves nothing
    write_request(base, "p2")
    (base / "closed").write_text("", encoding="utf-8")
    agent.load(str(base), agent.VERSION)
    assert not base.exists() and not agent._probes


def test_a_loader_of_another_version_installs_nothing(base):
    write_request(base, "p1")
    agent.load(str(base), "0")
    assert (
        json.loads((base / "agent.json").read_text(encoding="utf-8"))["error"] == "another version is loaded"
    )
    assert (base / "req-p1.json").exists()


def test_the_agent_never_raises_into_the_target(tmp_path):
    agent.load(str(tmp_path / "missing"), agent.VERSION)  # nothing to read, nothing raised


@needs_monitoring
def test_captures_beyond_the_pending_limit_are_dropped_and_counted(base, monkeypatch):
    monkeypatch.setattr(agent, "PENDING_LIMIT", 10)
    write_request(base, "p1", maxCaptures=2)
    agent.load(str(base), agent.VERSION)
    with Caller(probed.handle, 3, "b"):
        until(lambda: status(base, "p1")["state"] == "Ended")
    shown = status(base, "p1")
    assert (shown["captured"], shown["written"], shown["dropped"]) == (2, 0, 2)


@needs_monitoring
@posix_only
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_forked_child_starts_with_the_probe_cleared(base):
    write_request(base, "p1")
    agent.load(str(base), agent.VERSION)
    tool = agent._tool
    reader, writer = os.pipe()
    child = os.fork()
    if child == 0:  # pragma: no cover - the child reports through the pipe
        cleared = sys.monitoring.get_tool(tool) is None and not agent._probes and agent._tool is None
        os.write(writer, b"1" if cleared else b"0")
        os._exit(0)
    os.close(writer)
    assert os.read(reader, 1) == b"1"
    os.close(reader)
    os.waitpid(child, 0)
    assert sys.monitoring.get_tool(tool) == agent.TOOL_NAME  # the parent keeps its probe


@needs_monitoring
@posix_only
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_child_forked_while_another_thread_holds_the_lock_can_install(base):
    elsewhere = base.parent / "child"
    elsewhere.mkdir()
    write_request(elsewhere, "p1")
    held, done = threading.Event(), threading.Event()

    def hold():
        with agent._lock:
            held.set()
            done.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(10)
    reader, writer = os.pipe()
    try:
        child = os.fork()
        if child == 0:  # pragma: no cover - the child reports through the pipe
            agent.load(str(elsewhere), agent.VERSION)
            armed = json.loads((elsewhere / "probe-p1.json").read_text(encoding="utf-8"))["state"] == "Armed"
            os.write(writer, b"1" if armed else b"0")
            os._exit(0)
    finally:
        done.set()
        holder.join()
    os.close(writer)
    ready, _, _ = select.select([reader], [], [], 10)
    if not ready:  # the child hangs on the lock it inherited held
        os.kill(child, signal.SIGKILL)
    os.waitpid(child, 0)
    answer = os.read(reader, 1) if ready else b""
    os.close(reader)
    assert answer == b"1"


class _Watched:
    """agent._lock, telling when someone starts waiting for it."""

    def __init__(self, lock):
        self.lock = lock
        self.waiting = threading.Event()

    def __enter__(self):
        self.waiting.set()
        self.lock.acquire()

    def __exit__(self, *_):
        self.lock.release()


@needs_monitoring
def test_the_tool_id_cannot_be_released_between_taking_it_and_arming_with_it(base, monkeypatch):
    real = agent._lock
    watched = _Watched(real)
    monkeypatch.setattr(agent, "_lock", watched)
    write_request(base, "p1")
    with real:
        loader = threading.Thread(target=agent.load, args=(str(base), agent.VERSION))
        loader.start()
        assert watched.waiting.wait(10)
        agent._release_tool()  # what the agent's thread does once the last probe ended
    loader.join(10)
    shown = status(base, "p1")
    assert shown["state"] == "Armed", shown
    assert sys.monitoring.get_tool(agent._tool) == agent.TOOL_NAME
