"""A program the debug-profile tests run under the debugger. No debugger code in it.

Lines the tests break on carry a marker comment. It has to run on every CPython the
tests use as a target, so nothing newer than 3.9 is used here.

    python app.py [once|forever|raise|exit|children|asyncio]
"""

import asyncio
import subprocess
import sys
import threading
import time

REPR_CALLS = []
GETTER_CALLS = []
STR_CALLS = []
TICKS = [0]


class Order:
    def __init__(self, number):
        self.number = number

    def __repr__(self):
        REPR_CALLS.append(self.number)
        return f"Order({self.number})"

    @property
    def label(self):
        GETTER_CALLS.append(self.number)
        return f"order {self.number}"


class Declined(ValueError):
    def __str__(self):
        STR_CALLS.append(self.args)
        return super().__str__()


def price(order, items):
    total = sum(items)  # PRICE_LINE
    return total  # RETURN_LINE


def caught():
    try:
        raise Declined("caught on purpose")  # CAUGHT_LINE
    except ValueError:
        return "handled"


def uncaught():
    raise KeyError("uncaught on purpose")  # UNCAUGHT_LINE


def tick():
    while True:
        TICKS[0] += 1  # TICK_LINE
        time.sleep(0.01)


async def leaf():
    await asyncio.sleep(0)  # LEAF_LINE
    return 1


async def gather():
    return await asyncio.gather(leaf(), leaf())


def main(mode):
    many = list(range(1000))
    print("app started", flush=True)
    print("to stderr", file=sys.stderr, flush=True)
    if mode == "raise":
        caught()  # RAISE_LINE
        uncaught()
    if mode == "children":
        subprocess.run([sys.executable, __file__, "once"], check=True)
    if mode == "asyncio":
        asyncio.run(gather())
    if mode == "forever":
        threading.Thread(target=tick, name="ticker", daemon=True).start()
        while True:
            time.sleep(0.05)  # FOREVER_LINE
    total = 0
    for number in range(5):
        total += price(Order(number), [1, 2, number])  # CALL_LINE
    print("total", total, flush=True)
    if mode == "exit":
        sys.exit(3)
    return many


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "once")
