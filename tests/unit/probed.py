"""Code that the probe tests install probes in, inside the test process.

Lines are found by their marker comment, never by number.
"""

import threading
import time


class Order:
    def __init__(self, order_id, customer):
        self.order_id = order_id
        self.customer = customer
        self.api_key = "not-a-real-key"


def handle(order_id, customer):
    order = Order(order_id, customer)
    api_token = "not-a-real-secret"
    items = [order_id, "x" * 300, {"password": "hidden", "n": 1}]
    total = order_id * 2  # PROBED_LINE
    return total, order, api_token, items


def hot(rounds):
    total = 0
    for value in range(rounds):
        total += value  # HOT_LINE
    return total


def header(a, b):  # DEF_LINE
    return a + b


class Caller:
    """Calls a function in a loop on a thread of its own, until stopped."""

    def __init__(self, function, *args, pause=0.005):
        self.calls = 0
        self._stop = threading.Event()
        self._function = function
        self._args = args
        self._pause = pause
        self._thread = threading.Thread(target=self._run, name="probed-caller", daemon=True)

    def _run(self):
        while not self._stop.is_set():
            self._function(*self._args)
            self.calls += 1
            time.sleep(self._pause)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join(5)


def line_of(marker: str) -> int:
    with open(__file__, encoding="utf-8") as source:
        for number, row in enumerate(source, 1):
            if marker in row and "line_of" not in row:
                return number
    raise LookupError(marker)
