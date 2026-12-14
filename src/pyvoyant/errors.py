"""The one kind of error a tool raises on purpose."""


class ToolFailure(Exception):
    """A condition the server explains to the caller.

    The message is the whole error result, so it has to say what to do next. It
    never contains a value read from a target. Any other exception reaching the
    tool boundary is a probable bug and is reported with its type.
    """
