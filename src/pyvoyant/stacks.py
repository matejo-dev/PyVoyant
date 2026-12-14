"""Thread stacks read from a target's memory with py-spy (ADR-0003).

Always in py-spy's non-stopping mode: the target is never suspended. Nothing
here runs code in the target.
"""

import json
import re
import sys
import sysconfig
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from pyvoyant import host
from pyvoyant.errors import ToolFailure
from pyvoyant.run import run
from pyvoyant.values import MAX_VARIABLES, Redactor

READ_TIMEOUT_SECONDS = 15.0
ATTEMPTS = 3
# With locals, a process with many threads and deep stacks: generous, but bounded.
OUTPUT_LIMIT = 64 * 1024 * 1024
_VERSION_LINE = re.compile(r"^Python v(\S+)", re.MULTILINE)

# (arguments after "py-spy") -> (exit code, stdout, stderr)
Runner = Callable[[list[str]], Awaitable[tuple[int, str, str]]]


def _py_spy() -> str:
    """The py-spy installed next to this interpreter, so PATH does not decide which one runs."""
    name = "py-spy.exe" if sys.platform == "win32" else "py-spy"
    candidate = Path(sysconfig.get_path("scripts")) / name
    return str(candidate) if candidate.exists() else name


# The parser reads py-spy 0.4's output (pyproject.toml pins 0.4.4). A py-spy of another
# version, found on PATH when none is installed next to this interpreter, is refused
# rather than misread.
READER_VERSION = "0.4."
_refused: dict[str, str | None] = {}  # each py-spy asked once: why it is refused, or None


async def _check_reader(binary: str) -> None:
    if binary not in _refused:
        done = await run([binary, "--version"], timeout=READ_TIMEOUT_SECONDS, limit=4096)
        said = done.out.strip()
        fits = done.code == 0 and said.startswith(f"py-spy {READER_VERSION}")
        _refused[binary] = None if fits else f"{binary} answers {said or 'nothing'!r} to --version"
    if _refused[binary]:
        raise ToolFailure(
            f"The stacks cannot be read: this server reads py-spy {READER_VERSION}x, and "
            f"{_refused[binary]}. Install the server with its requirements, which bring that py-spy."
        )


async def run_py_spy(arguments: list[str]) -> tuple[int, str, str]:
    binary = _py_spy()
    await _check_reader(binary)
    done = await run([binary, *arguments], timeout=READ_TIMEOUT_SECONDS, limit=OUTPUT_LIMIT)
    return done.code, done.out, done.err


def _reason(stderr: str) -> str:
    """The reader's own explanation, reduced to its last meaningful line."""
    rows = [row.strip() for row in stderr.splitlines() if row.strip()]
    return rows[-1][:300] if rows else "no explanation given"


class StackReader:
    def __init__(self, runner: Runner = run_py_spy):
        self._run = runner

    async def _dump(self, pid: int, *options: str) -> str:
        """One successful read, retried: a read of a running process can fail midway."""
        stderr = ""
        for _ in range(ATTEMPTS):
            try:
                code, out, stderr = await self._run(["dump", "--pid", str(pid), "--nonblocking", *options])
            except TimeoutError:
                stderr = f"no answer in {READ_TIMEOUT_SECONDS:.0f} s"
                continue
            if code == 0:
                return out
        raise ToolFailure(
            f"The stacks of process {pid} could not be read: {_reason(stderr)}. "
            f"{host.READ_ACCESS}; session_status reports what this target supports."
        )

    async def probe(self, pid: int) -> str | None:
        """Tries one read and returns the target's Python version.

        This is how the 'stacks' capability is decided: by trying, not by predicting
        from users and capabilities.
        """
        match = _VERSION_LINE.search(await self._dump(pid))
        return match.group(1) if match else None

    async def read(
        self, pid: int, *, with_locals: bool, max_frames: int, redactor: Redactor
    ) -> list[dict[str, Any]]:
        options = ["--json", "--locals"] if with_locals else ["--json"]
        raw = await self._dump(pid, *options)
        try:
            threads = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ToolFailure(f"The stack reader returned output that is not JSON ({error.msg}).") from error
        return [_thread(t, with_locals, max_frames, redactor) for t in threads]


def _thread(raw: dict[str, Any], with_locals: bool, max_frames: int, redactor: Redactor) -> dict[str, Any]:
    frames = raw.get("frames") or []
    thread: dict[str, Any] = {}
    # Absent on CPython 3.9: py-spy 0.4.4 has no OS thread id there.
    os_thread_id = raw.get("os_thread_id")
    if os_thread_id is not None:
        thread["osThreadId"] = os_thread_id
    if raw.get("thread_name"):
        thread["name"] = raw["thread_name"]
    if os_thread_id is not None:
        # Idle is the state of the OS thread: without its id the reader cannot tell
        # and reports every thread as active, so nothing is claimed.
        thread["idle"] = not raw.get("active", False)
    thread["holdsGil"] = bool(raw.get("owns_gil", False))
    thread["frames"] = [_frame(f, with_locals, redactor) for f in frames[:max_frames]]
    if len(frames) > max_frames:
        thread["framesTruncated"] = True
    return thread


def _frame(raw: dict[str, Any], with_locals: bool, redactor: Redactor) -> dict[str, Any]:
    frame: dict[str, Any] = {
        "function": raw.get("name"),
        "file": raw.get("filename"),
        "line": raw.get("line"),
    }
    if with_locals:
        variables = raw.get("locals") or []
        frame["locals"] = [
            {
                "name": v["name"],
                "value": redactor.render(v["name"], v.get("repr") or ""),
                **({"argument": True} if v.get("arg") else {}),
            }
            for v in variables[:MAX_VARIABLES]
        ]
        if len(variables) > MAX_VARIABLES:
            frame["localsTruncated"] = True
    return frame
