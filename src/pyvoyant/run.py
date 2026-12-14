"""Runs a helper program with bounded time and bounded output.

Every program the server starts reads or runs something the target controls, so its
output is untrusted: it may never end, never stop writing, or leave children behind
that keep its pipes open. On Linux the program leads a process group of its own; on
Windows it runs in a Job Object of its own (pyvoyant.winapi). Either way, ending the
program reaches everything it started.
"""

import asyncio
import contextlib
import os
import signal
import sys
from dataclasses import dataclass
from typing import Any

from pyvoyant.errors import ToolFailure

STDERR_TAIL = 4096
# How long a killed program and its pipes get to wind down before they are abandoned.
STOP_GRACE_SECONDS = 5.0
_CHUNK = 65536


@dataclass(frozen=True)
class Completed:
    code: int
    out: str
    err: str


class _TooLarge(Exception):
    pass


async def _read_bounded(stream: asyncio.StreamReader, limit: int) -> bytes:
    data = bytearray()
    while chunk := await stream.read(_CHUNK):
        data += chunk
        if len(data) > limit:
            raise _TooLarge
    return bytes(data)


async def _read_tail(stream: asyncio.StreamReader) -> bytes:
    tail = b""
    while chunk := await stream.read(_CHUNK):
        tail = (tail + chunk)[-STDERR_TAIL:]
    return tail


async def _discard(stream: asyncio.StreamReader) -> None:
    while await stream.read(_CHUNK):
        pass


async def _stop(process: asyncio.subprocess.Process, readers: list[asyncio.Task], job: Any) -> None:
    """Kills the program and whatever it started, then lets the pipes reach their end.

    A pipe nobody reads stays paused and never reports that it closed, and waiting
    for the process waits for its pipes too: without the draining below, that wait
    can last forever (seen on CPython 3.12).
    """
    # The program leads its own process group (start_new_session), so this also reaches
    # children it left behind holding the pipes, even after the program itself exited:
    # the kernel does not reuse its pid while a member of its group is alive.
    if job is not None:
        job.terminate()  # the program and everything it started, which the job holds
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    for reader in readers:
        reader.cancel()
    await asyncio.gather(*readers, return_exceptions=True)
    assert process.stdout is not None and process.stderr is not None
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(
            asyncio.gather(_discard(process.stdout), _discard(process.stderr), process.wait()),
            STOP_GRACE_SECONDS,
        )


async def _start(argv: list[str], env: dict[str, str] | None, single_process: bool) -> tuple[Any, Any]:
    pipes: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "env": env,
    }
    if sys.platform != "win32":
        return await asyncio.create_subprocess_exec(*argv, start_new_session=True, **pipes), None
    from pyvoyant.winapi import Job, start_in_job

    job = Job(single_process=single_process)
    try:
        return await start_in_job(job, argv, **pipes), job
    except BaseException:
        job.close()
        raise


async def run(
    argv: list[str],
    *,
    timeout: float,
    limit: int,
    env: dict[str, str] | None = None,
    single_process: bool = False,
) -> Completed:
    """Runs ``argv`` to the end, with ``env`` as its whole environment when given.

    Raises TimeoutError when it takes longer than ``timeout`` seconds, ToolFailure when
    it cannot be started or writes more than ``limit`` bytes. In both cases the program
    is killed before this returns. ``single_process``: on Windows, the program may start
    no other process (its job refuses them); on Linux the peer helper limits itself.
    """
    try:
        process, job = await _start(argv, env, single_process)
    except OSError as error:
        raise ToolFailure(f"The program {argv[0]} could not be started: {error.strerror}.") from error
    assert process.stdout is not None and process.stderr is not None
    readers = [
        asyncio.create_task(_read_bounded(process.stdout, limit)),
        asyncio.create_task(_read_tail(process.stderr)),
    ]
    finished = False
    try:
        async with asyncio.timeout(timeout):
            out, err = await asyncio.gather(*readers)
            code = await process.wait()
        finished = True
    except _TooLarge:
        raise ToolFailure(
            f"The program {argv[0]} wrote more than {limit} bytes; its output was discarded."
        ) from None
    finally:
        if not finished:
            await _stop(process, readers, job)
        if job is not None:
            job.close()  # whatever the program left running ends with it
    return Completed(code, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))
