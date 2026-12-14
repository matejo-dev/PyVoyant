"""The protocol connection against a scripted peer: framing, answers, reverse requests, bounds.

The real adapter is exercised end to end in test_debug_profile.py; these cases are the
ones a well-behaved adapter never produces, so only a scripted peer can show them.
"""

import asyncio
import json

import pytest

from pyvoyant.debug import dap


class Peer:
    """The other end: feeds the reader and decodes what the connection writes."""

    def __init__(self):
        self.reader = asyncio.StreamReader()
        self.written = bytearray()
        self.events: list[tuple[str, dict]] = []

    def write(self, data: bytes) -> None:
        self.written += data

    def close(self) -> None:
        self.reader.feed_eof()

    def feed(self, message: dict) -> None:
        body = json.dumps(message).encode("utf-8")
        self.reader.feed_data(b"Content-Length: %d\r\n\r\n" % len(body) + body)

    def sent(self) -> list[dict]:
        messages, data = [], bytes(self.written)
        while data:
            header, _, rest = data.partition(b"\r\n\r\n")
            length = int(header.split(b":")[1])
            messages.append(json.loads(rest[:length]))
            data = rest[length:]
        return messages

    def connect(self, on_request=None) -> dap.Connection:
        return dap.Connection(
            self.reader,
            self,
            on_event=lambda name, body: self.events.append((name, body)),
            on_request=on_request,
        )


async def test_a_response_answers_its_request_and_an_event_reaches_the_handler():
    peer = Peer()
    connection = peer.connect()
    pending = asyncio.create_task(connection.request("threads"))
    await asyncio.sleep(0)
    [request] = peer.sent()
    assert request == {"type": "request", "command": "threads", "arguments": {}, "seq": 1}
    peer.feed({"type": "event", "event": "output", "body": {"output": "hi"}})
    peer.feed({"type": "response", "request_seq": 1, "success": True, "body": {"threads": []}})
    assert await pending == {"threads": []}
    assert peer.events == [("output", {"output": "hi"})]
    await connection.close()


async def test_a_refusal_carries_the_adapter_text():
    peer = Peer()
    connection = peer.connect()
    first = connection.send("evaluate", {"expression": "x"})
    second = connection.send("scopes", {"frameId": 9})
    peer.feed({"type": "response", "request_seq": 1, "success": False, "message": "name 'x' is not defined"})
    peer.feed(
        {"type": "response", "request_seq": 2, "success": False, "body": {"error": {"format": "Bad frame"}}}
    )
    peer.feed({"type": "response", "request_seq": 99, "success": True})  # nobody asked: ignored
    with pytest.raises(dap.DapError, match="name 'x' is not defined"):
        await first
    with pytest.raises(dap.DapError, match="Bad frame"):
        await second
    await connection.close()


async def test_an_unanswered_request_times_out_with_its_name():
    peer = Peer()
    connection = peer.connect()
    with pytest.raises(dap.DapError, match="did not answer 'pause' within 0 s"):
        await connection.request("pause", timeout=0.05)
    await connection.close()


async def test_the_end_of_the_connection_fails_what_is_pending_and_what_comes_after():
    peer = Peer()
    connection = peer.connect()
    pending = connection.send("continue")
    peer.close()
    with pytest.raises(dap.DapClosed):
        await pending
    await connection.closed.wait()
    assert peer.events[-1] == ("pyvoyant/closed", {})
    with pytest.raises(dap.DapClosed):
        await connection.send("threads")
    await connection.close()


@pytest.mark.parametrize(
    "data",
    [
        b"Content-Length: 0\r\n\r\n",
        b"Content-Length: %d\r\n\r\n" % (dap.MAX_MESSAGE_BYTES + 1),
        b"Content-Type: json\r\n\r\n{}",
        b"X: y\r\n" * (dap.MAX_HEADER_LINES + 1),
        b"Content-Length: 2\r\n\r\n[]",
        b"Content-Length: 5\r\n\r\nnope!",
        b"Content-Length: nine\r\n\r\n",
    ],
    ids=["empty", "too large", "no length", "endless headers", "not an object", "not json", "bad length"],
)
async def test_a_malformed_message_ends_the_connection(data):
    peer = Peer()
    connection = peer.connect()
    pending = connection.send("threads")
    peer.reader.feed_data(data)
    with pytest.raises(dap.DapClosed):
        await pending
    assert connection.closed.is_set()
    await connection.close()


async def test_a_reverse_request_is_answered_by_the_handler_or_refused():
    peer = Peer()
    seen = []

    async def on_request(command, arguments):
        seen.append((command, arguments))
        if command == "runInTerminal":
            raise dap.DapError("not here")
        return {"accepted": True}

    connection = peer.connect(on_request)
    peer.feed({"type": "request", "seq": 5, "command": "startDebugging", "arguments": {"request": "attach"}})
    peer.feed({"type": "request", "seq": 6, "command": "runInTerminal"})
    for _ in range(20):
        await asyncio.sleep(0)
    answers = {message["request_seq"]: message for message in peer.sent()}
    assert seen == [("startDebugging", {"request": "attach"}), ("runInTerminal", {})]
    assert answers[5]["success"] is True and answers[5]["body"] == {"accepted": True}
    assert answers[6]["success"] is False and answers[6]["message"] == "not here"
    await connection.close()


async def test_without_a_handler_every_reverse_request_is_refused():
    peer = Peer()
    connection = peer.connect()
    peer.feed({"type": "request", "seq": 3, "command": "startDebugging"})
    for _ in range(20):
        await asyncio.sleep(0)
    [answer] = peer.sent()
    assert answer["success"] is False and "not supported by this client" in answer["message"]
    await connection.close()
