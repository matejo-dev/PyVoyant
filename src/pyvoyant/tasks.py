"""The asyncio tasks of a target, read with CPython's own remote reader (ADR-0003).

The reader is a private module of the standard library from CPython 3.14 on. It has
to be an interpreter of the target's CPython version, seeing the target's files, so it
runs next to the target (pyvoyant.host.run_beside): in the server's own interpreter when
that is the target's version (ADR-0006), otherwise in the target's.
Like py-spy it reads memory: the target is not stopped and nothing runs in it. Its
output comes from the target's software and is validated as untrusted.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from pyvoyant import host
from pyvoyant.errors import ToolFailure
from pyvoyant.peer import SETUP_FAILED
from pyvoyant.values import CUT_MARK, MAX_TEXT

READ_TIMEOUT_SECONDS = 15.0
ATTEMPTS = 3
# Parsing is the server's cost: about 35 bytes of memory per byte of adversarial output
# (measured with tracemalloc, CPython 3.11). 4 MiB holds over ten thousand real tasks.
OUTPUT_LIMIT = 4 * 1024 * 1024
MAX_TASKS = 20_000
MAX_STACK = 50
MAX_WAITERS = 1000
# Bounds chosen so that one task stays well under the 256 KiB result limit even when
# every character needs a 6-byte JSON escape.
MAX_PATH = 300
MAX_ID = 2**64
MAX_LINE = 2**31
MINIMUM = (3, 14)
NO_READER = 3

# Runs in an interpreter of the target's version, next to the target. Kept to what that
# interpreter does on its own: read the target's memory and print plain lists.
SCRIPT = """\
import json, sys
try:
    import _remote_debugging
except ImportError:
    sys.stderr.write("this interpreter has no remote task reader\\n")
    sys.exit(3)
rows = []
try:
    threads = _remote_debugging.RemoteUnwinder(int(sys.argv[1])).get_all_awaited_by()
except RuntimeError as error:
    # Raised when the target never imported asyncio: it has no tasks to list.
    if "AsyncioDebug section not available" not in str(error):
        raise
    threads = []
for thread in threads:
    if sys.argv[2] == "count":
        rows.extend([0] * len(thread.awaited_by))
        continue
    for task in thread.awaited_by:
        rows.append([
            thread.thread_id, task.task_id, task.task_name,
            [[f.funcname, f.filename, f.lineno] for c in task.coroutine_stack for f in c.call_stack],
            # Despite its name, task_name of a waiter holds the waiting task's id.
            [w.task_name for w in task.awaited_by],
        ])
sys.stdout.write(json.dumps(len(rows) if sys.argv[2] == "count" else rows))
"""

# (pid, start ticks, "count" or "tasks", the target's CPython version) -> (exit code, stdout, stderr)
Runner = Callable[[int, int, str, str | None], Awaitable[tuple[int, str, str]]]


async def run_reader(
    pid: int, start_ticks: int, mode: str, python_version: str | None
) -> tuple[int, str, str]:
    # Run as -I -S: no environment, no user site, not even the target's .pth files.
    done = await host.run_beside(
        pid,
        start_ticks,
        SCRIPT,
        [str(pid), mode],
        python_version=python_version,
        timeout=READ_TIMEOUT_SECONDS,
        limit=OUTPUT_LIMIT,
    )
    return done.code, done.out, done.err


def _version(text: str | None) -> tuple[int, int] | None:
    try:
        major, minor = (text or "").split(".")[:2]
        return int(major), int(minor)
    except ValueError:
        return None


def _explain(code: int | None, stderr: str) -> str:
    """Why a read failed, in the server's words only.

    The interpreter's own stderr is discarded by the launcher; what remains on stderr
    after SETUP_FAILED is the launcher's message.
    """
    if code == SETUP_FAILED:
        rows = [row.strip() for row in stderr.splitlines() if row.startswith("pyvoyant.peer: ")]
        return rows[-1].removeprefix("pyvoyant.peer: ")[:300] if rows else "the helper could not be started"
    if code == NO_READER:
        return "this target's interpreter has no remote task reader"
    if code is None:
        return f"no answer in {READ_TIMEOUT_SECONDS:.0f} s"
    return f"the reader stopped with exit code {code}"


class TaskReader:
    def __init__(self, runner: Runner = run_reader):
        self._run = runner

    def unsupported(self, python_version: str | None) -> str | None:
        """Why this target cannot be read, when its version already says so."""
        version = _version(python_version)
        if version is not None and version < MINIMUM:
            return f"Listing asyncio tasks needs CPython 3.14 or newer; this target runs {python_version}."
        return None

    async def probe(self, pid: int, start_ticks: int, python_version: str | None) -> int:
        """Tries a read that returns only the number of tasks: the capability check."""
        raw = await self._attempt(pid, start_ticks, python_version, "count")
        try:
            count = json.loads(raw)
        except ValueError:
            count = None
        if type(count) is not int:
            raise ToolFailure("The task reader returned data in an unexpected shape; nothing was used.")
        return count

    async def read(self, pid: int, start_ticks: int, python_version: str | None) -> list[dict[str, Any]]:
        raw = await self._attempt(pid, start_ticks, python_version, "tasks")
        # Off the event loop: a large answer must not stall the server's other calls.
        return await asyncio.to_thread(_parse, raw)

    async def _attempt(self, pid: int, start_ticks: int, python_version: str | None, mode: str) -> str:
        reason = self.unsupported(python_version)
        if reason:
            raise ToolFailure(reason)
        code: int | None = None
        stderr = ""
        for _ in range(ATTEMPTS):
            try:
                code, out, stderr = await self._run(pid, start_ticks, mode, python_version)
            except TimeoutError:
                code, stderr = None, ""
                continue
            if code == 0:
                return out
            if code in (SETUP_FAILED, NO_READER):
                break  # retrying cannot change these
        raise ToolFailure(
            f"The asyncio tasks of process {pid} could not be read: {_explain(code, stderr)}. "
            f"Reading them needs a CPython 3.14+ target started as python, and {host.HELPER_ACCESS}; "
            "session_status reports what this target supports."
        )


MAX_SAMPLES = 5


def has_function(task: dict[str, Any], function: str) -> bool:
    """Whether a frame of the task's coroutine stack is that function: its name as listed
    (`Lock.acquire`), or the last part of it (`acquire`)."""
    return any(
        frame["function"] == function or frame["function"].endswith("." + function)
        for frame in task["coroutineStack"]
    )


def group_by_stack(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One item per distinct coroutine stack of one read, largest group first.

    The key is the frames only (function, file, line) and whether the stack was cut: a
    task's id, name, thread and waiters differ per task and would leave every group at
    one. Ties are ordered by the stack itself, so that the order never depends on the
    order the reader returned. Samples are the lowest task ids of the group.
    """
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for task in tasks:
        frames = tuple((f["function"], f["file"], f["line"]) for f in task["coroutineStack"])
        groups.setdefault((frames, bool(task.get("coroutineStackTruncated"))), []).append(task)
    items = []
    for (_, truncated), members in sorted(groups.items(), key=lambda group: (-len(group[1]), group[0])):
        group: dict[str, Any] = {"count": len(members), "coroutineStack": members[0]["coroutineStack"]}
        if truncated:
            group["coroutineStackTruncated"] = True
        samples = sorted(members, key=lambda task: int(task["taskId"], 16))[:MAX_SAMPLES]
        group["samples"] = [
            {"taskId": task["taskId"], **({"name": task["name"]} if "name" in task else {})}
            for task in samples
        ]
        items.append(group)
    return items


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError
    return value if len(value) <= limit else value[:limit] + CUT_MARK


def _integer(value: Any, limit: int = MAX_ID) -> int:
    if type(value) is not int or not 0 <= value < limit:
        raise ValueError
    return value


def _parse(raw: str) -> list[dict[str, Any]]:
    try:
        rows = json.loads(raw)
        if not isinstance(rows, list):
            raise ValueError
        if len(rows) > MAX_TASKS:
            raise ToolFailure(f"The target has more than {MAX_TASKS} asyncio tasks; they are not listed.")
        return [_task(row) for row in rows]
    # RecursionError: deeply nested JSON, which the target's interpreter can produce.
    except (ValueError, TypeError, RecursionError) as error:
        raise ToolFailure(
            "The task reader returned data in an unexpected shape; nothing was used."
        ) from error


def _task(row: Any) -> dict[str, Any]:
    thread, task_id, name, frames, waiters = row
    if not isinstance(frames, list) or not isinstance(waiters, list):
        raise ValueError
    task: dict[str, Any] = {"taskId": hex(_integer(task_id))}
    if name is not None:
        task["name"] = _text(name, MAX_TEXT)
    if _integer(thread):
        task["osThreadId"] = thread
    stack = []
    for function, file, line in frames[:MAX_STACK]:
        stack.append(
            {
                "function": _text(function, MAX_PATH),
                "file": _text(file, MAX_PATH),
                "line": _integer(line, MAX_LINE),
            }
        )
    task["coroutineStack"] = stack
    if len(frames) > MAX_STACK:
        task["coroutineStackTruncated"] = True
    # A waiter that is not a task (a bare future) has no id: it is left out.
    awaited_by = [hex(w) for w in waiters if type(w) is int and 0 <= w < MAX_ID]
    task["awaitedBy"] = awaited_by[:MAX_WAITERS]
    if len(awaited_by) > MAX_WAITERS:
        task["awaitedByTruncated"] = True
    return task
