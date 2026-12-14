# The process the integration tests read: hung on purpose, with a secret in a local.
# It also passes its own wall-clock start, so that the server's `startedAt`, which is
# computed from /proc, can be checked against an independent source.
# It has to run unchanged on every supported CPython, so nothing newer than 3.9.
#
#   MainThread     an event loop: two tasks awaited by a third, and a ticker that
#                  keeps the thread running Python (a probe installs only then)
#   worker-stuck   deadlocked on a lock it already holds
#   worker-spin    pure Python, never blocks for long
#   side-loop      a second event loop, on a thread that is not the main one
import asyncio
import threading
import time

STARTED = int(time.time())  # as early as the script can take it


def spin():
    counter = 0
    while True:
        counter += 1
        if counter % 1_000_000 == 0:
            time.sleep(0.001)


def take_twice(lock, order_id, started):
    customer = "acme"
    api_token = "not-a-real-secret"
    with lock:
        lock.acquire()  # DEADLOCK_LINE: never returns
    return customer, api_token, order_id, started


async def leaf(delay):
    await asyncio.sleep(delay)  # LEAF_LINE


async def gatherer():
    await asyncio.gather(leaf(3600), leaf(7200))


async def serve(name):
    await asyncio.get_event_loop().create_task(gatherer(), name=name)


def checkout(order_id, customer):
    card_token = "not-a-real-card"
    total = order_id * 3  # PROBE_LINE
    return total, card_token


async def tick():
    number = 0
    while True:
        number += 1
        checkout(number, "acme")
        await asyncio.sleep(0.05)


async def main():
    asyncio.get_event_loop().create_task(tick(), name="ticker")
    await serve("gatherer")


threading.Thread(target=spin, name="worker-spin", daemon=True).start()
threading.Thread(
    target=take_twice, args=(threading.Lock(), 42, STARTED), name="worker-stuck", daemon=True
).start()
threading.Thread(target=lambda: asyncio.run(serve("side-gatherer")), name="side-loop", daemon=True).start()
asyncio.run(main())
