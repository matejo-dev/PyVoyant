"""Bounds and redaction for values read from a target's memory.

The stack reader hands over each value already rendered as text; nothing here
can run code in the target. See docs/tool-contract.md, "Values read from a target".
"""

MAX_TEXT = 200
MAX_VARIABLES = 50
CUT_MARK = "...<cut>"
REDACTED = "<redacted>"

DEFAULT_REDACTION = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "privatekey",
)

_CONTAINER_OPENERS = ("{", "[", "(")


def _normalise(name: str) -> str:
    return name.lower().replace("_", "").replace("-", "")


class Redactor:
    """Decides, by name only, which values are replaced. Best-effort, not a privacy control."""

    def __init__(self, extra: tuple[str, ...] = ()):
        self._entries = tuple(dict.fromkeys(_normalise(e) for e in (*DEFAULT_REDACTION, *extra) if e.strip()))

    @property
    def entries(self) -> tuple[str, ...]:
        """The list, normalised: what a probe applies inside the target."""
        return self._entries

    def _mentions(self, text: str) -> bool:
        normalised = _normalise(text)
        return any(entry in normalised for entry in self._entries)

    def hides(self, name: str) -> bool:
        """Whether a value called ``name`` is redacted."""
        return self._mentions(name)

    def render(self, name: str, rendered: str) -> str:
        """The text to return for a variable called ``name`` whose value the reader rendered."""
        if self._mentions(name):
            return REDACTED
        # A container arrives as one string whose structure cannot be recovered
        # reliably: if a listed name appears anywhere in it, hide the whole value.
        if rendered.startswith(_CONTAINER_OPENERS) and self._mentions(rendered):
            return REDACTED
        if len(rendered) > MAX_TEXT:
            return rendered[:MAX_TEXT] + CUT_MARK
        return rendered
