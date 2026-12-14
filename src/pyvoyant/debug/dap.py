"""A Debug Adapter Protocol connection: requests, responses, events and reverse requests.

The other end is debugpy's adapter, a child process of the server (over its stdin and
stdout), or the adapter's listener for a child process of a debuggee (over a loopback
socket). Messages are bounded in size; a malformed one ends the connection.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

MAX_MESSAGE_BYTES = 32 * 1024 * 1024
MAX_HEADER_LINES = 16
log = logging.getLogger("pyvoyant.debug")

EventHandler = Callable[[str, dict[str, Any]], None]
# (command, arguments) -> response body; raising DapError answers with a failure.
RequestHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any] | None]]


class DapError(Exception):
    """The adapter refused a request. The message is the adapter's own text."""


class DapClosed(DapError):
    """The connection ended before the answer came."""


class DapTimeout(DapError):
    """No answer came in time: the adapter, or the target behind it, stopped answering."""


class _Malformed(Exception):
    pass


async def _read_message(reader: asyncio.StreamReader) -> dict[str, Any] | None:
    length = None
    for _ in range(MAX_HEADER_LINES):
        header = await reader.readline()
        if not header:
            return None
        if header in (b"\r\n", b"\n"):
            break
        name, _, value = header.decode("ascii", "replace").partition(":")
        if name.strip().lower() == "content-length":
            length = int(value.strip())
    else:
        raise _Malformed("too many header lines")
    if length is None or not 0 < length <= MAX_MESSAGE_BYTES:
        raise _Malformed(f"bad content length {length}")
    message = json.loads(await reader.readexactly(length))
    if not isinstance(message, dict):
        raise _Malformed("a message that is not an object")
    return message


class Connection:
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: Any,
        *,
        on_event: EventHandler,
        on_request: RequestHandler | None = None,
    ):
        self._reader = reader
        self._writer = writer
        self._on_event = on_event
        self._on_request = on_request
        self._seq = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._helpers: set[asyncio.Task[None]] = set()
        self.closed = asyncio.Event()
        self._task = asyncio.create_task(self._read_loop())

    def _write(self, message: dict[str, Any]) -> None:
        self._seq += 1
        message["seq"] = self._seq
        body = json.dumps(message).encode("utf-8")
        self._writer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)

    def send(self, command: str, arguments: dict[str, Any] | None = None) -> asyncio.Future[dict[str, Any]]:
        """Sends a request; the future resolves to the response body or raises DapError."""
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        if self.closed.is_set():
            future.set_exception(DapClosed("The debugger's connection has ended."))
            return future
        self._write({"type": "request", "command": command, "arguments": arguments or {}})
        self._pending[self._seq] = future
        # A caller that stopped waiting (a timeout) does not retrieve a later failure.
        future.add_done_callback(lambda done: done.cancelled() or done.exception())
        return future

    async def request(
        self, command: str, arguments: dict[str, Any] | None = None, *, timeout: float = 30.0
    ) -> dict[str, Any]:
        future = self.send(command, arguments)
        try:
            async with asyncio.timeout(timeout):
                return await asyncio.shield(future)
        except TimeoutError:
            raise DapTimeout(f"The debugger did not answer '{command}' within {timeout:.0f} s.") from None

    async def _read_loop(self) -> None:
        try:
            while (message := await _read_message(self._reader)) is not None:
                self._dispatch(message)
        except (_Malformed, ValueError, asyncio.IncompleteReadError, ConnectionError) as error:
            log.warning("debug adapter connection ended: %s", error)
        finally:
            self.closed.set()
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(DapClosed("The debugger's connection has ended."))
            self._pending.clear()
            with contextlib.suppress(Exception):
                self._on_event("pyvoyant/closed", {})

    def _dispatch(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "response":
            future = self._pending.pop(message.get("request_seq"), None)  # type: ignore[arg-type]
            if future is None or future.done():
                return
            if message.get("success"):
                future.set_result(message.get("body") or {})
            else:
                body = message.get("body") or {}
                text = message.get("message") or (body.get("error") or {}).get("format") or "refused"
                future.set_exception(DapError(str(text)))
        elif kind == "event":
            self._on_event(str(message.get("event")), message.get("body") or {})
        elif kind == "request":
            task = asyncio.create_task(self._answer(message))
            self._helpers.add(task)
            task.add_done_callback(self._helpers.discard)

    async def _answer(self, request: dict[str, Any]) -> None:
        command = str(request.get("command"))
        response: dict[str, Any] = {"type": "response", "request_seq": request.get("seq"), "command": command}
        try:
            if self._on_request is None:
                raise DapError(f"'{command}' is not supported by this client.")
            body = await self._on_request(command, request.get("arguments") or {})
            response.update(success=True, body=body or {})
        except DapError as error:
            response.update(success=False, message=str(error))
        if not self.closed.is_set():
            self._write(response)

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            self._writer.close()
        self._task.cancel()
        await asyncio.gather(self._task, *self._helpers, return_exceptions=True)
