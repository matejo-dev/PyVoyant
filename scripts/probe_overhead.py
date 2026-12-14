"""What a line probe costs the process it runs in: the figures quoted in docs/tool-contract.md.

Runs the real probe agent (src/pyvoyant/agent.py) with the real sys.monitoring, in this
process, driven through its files as a server would drive it; only the injection is
left out. Needs CPython 3.14 and only the standard library:

    docker run --rm -v "$PWD:/repo:ro" python:3.14-slim python /repo/scripts/probe_overhead.py

Measures: the cost of one capture under the contract's value rules; the cost of
re-arming a function (its next call, once per line); the throughput of a hot loop with
and without a probe on it, and how often the probe was called; and how long an install
keeps the main thread against the number of objects the install scans.
"""

import contextlib
import gc
import json
import os
import statistics
import sys
import tempfile
import time
import types

AGENT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "pyvoyant", "agent.py")
HERE = os.path.abspath(__file__)
ENTRIES = ["password", "secret", "token", "apikey"]

agent = types.ModuleType("_pyvoyant_agent")
with open(AGENT, "rb") as _source:
    exec(compile(_source.read(), AGENT, "exec"), agent.__dict__)
agent.VERSION = "overhead"
sys.modules[agent.MODULE_NAME] = agent


class Order:
    def __init__(self, order_id, customer):
        self.order_id = order_id
        self.customer = customer
        self.api_key = "not-a-real-key"


def handle(order_id, customer):
    order = Order(order_id, customer)
    api_token = "not-a-real-secret"
    items = [order_id, "x" * 300, {"password": "hidden", "n": 1}]
    headers = {"Accept": "json", "X-Id": str(order_id)}
    total = order_id * 2  # CAPTURED
    return total, order, api_token, items, headers


def hot(rounds):
    total = 0
    for value in range(rounds):
        total += value  # HOT
        total ^= 1
    return total


def line_of(marker):
    with open(HERE, encoding="utf-8") as source:
        for number, row in enumerate(source, 1):
            if row.rstrip().endswith("# " + marker):
                return number
    raise LookupError(marker)


def request(base, probe_id, line, interval_ms):
    shown = {
        "probeId": probe_id,
        "file": HERE,
        "content": None,
        "line": line,
        "maxCaptures": 1000,
        "intervalMs": interval_ms,
        "expiresAt": time.time() + 600,
        "redaction": ENTRIES,
    }
    with open(os.path.join(base, f"req-{probe_id}.json"), "w", encoding="utf-8") as out:
        json.dump(shown, out)


def status(base, probe_id):
    with open(os.path.join(base, f"probe-{probe_id}.json"), encoding="utf-8") as source:
        return json.load(source)


def stop(base, probe_id):
    with open(os.path.join(base, f"stop-{probe_id}"), "w", encoding="utf-8"):
        pass
    deadline = time.monotonic() + 5
    while (agent._probes or agent._thread is not None) and time.monotonic() < deadline:
        time.sleep(0.01)
    for name in os.listdir(base):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(base, name))


def throughput(seconds):
    passes = 0
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        hot(1000)
        passes += 1
    return passes / seconds


def capture_cost():
    frames = []
    namespace = {"grab": lambda: frames.append(sys._getframe(1)), "Order": Order}
    exec(
        "def handler(order_id, customer):\n"
        "    order = Order(order_id, customer)\n"
        "    api_token = 'not-a-real-secret'\n"
        "    items = [order_id, 'x' * 300, {'password': 'hidden', 'n': 1}]\n"
        "    headers = {'Accept': 'json', 'X-Id': str(order_id)}\n"
        "    grab()\n",
        namespace,
    )
    namespace["handler"](7, "acme")
    times = []
    for _ in range(2000):
        started = time.perf_counter_ns()
        agent.capture(frames[0], "p1", tuple(ENTRIES))
        times.append(time.perf_counter_ns() - started)
    times.sort()
    return times[len(times) // 2] / 1000, times[int(len(times) * 0.99)] / 1000


def rearm_cost(lines):
    """Extra time of the first call of a function of ``lines`` lines after a re-arm."""
    body = "".join("    x += 1\n" for _ in range(lines))
    namespace = {}
    exec(f"def straight():\n    x = 0\n{body}    return x\n", namespace)
    straight = namespace["straight"]
    code = straight.__code__
    monitoring = sys.monitoring
    tool = 3 if monitoring.get_tool(3) is None else 4
    monitoring.use_tool_id(tool, "overhead")
    monitoring.register_callback(tool, monitoring.events.LINE, lambda _code, _line: monitoring.DISABLE)
    plain, rearmed = [], []
    try:
        for _ in range(500):
            started = time.perf_counter_ns()
            straight()
            plain.append(time.perf_counter_ns() - started)
            started = time.perf_counter_ns()
            monitoring.set_local_events(tool, code, 0)
            monitoring.set_local_events(tool, code, monitoring.events.LINE)
            straight()
            rearmed.append(time.perf_counter_ns() - started)
    finally:
        monitoring.set_local_events(tool, code, 0)
        monitoring.register_callback(tool, monitoring.events.LINE, None)
        monitoring.free_tool_id(tool)
    return (statistics.median(rearmed) - statistics.median(plain)) / 1000


def main():
    if sys.version_info < (3, 14):
        sys.exit("needs CPython 3.14, as probes do")
    print("CPython", sys.version.split()[0])
    median, p99 = capture_cost()
    print(f"one capture: median {median:.1f} us, 99th percentile {p99:.1f} us")
    for lines in (10, 100, 1000):
        print(f"re-arming a function of {lines} lines: +{rearm_cost(lines):.1f} us on its next call")

    base = tempfile.mkdtemp()
    windows = {"no probe": [], "probe, intervalMs 100": [], "probe, intervalMs 1000": []}
    calls = {}
    for _round in range(5):  # alternating windows, so that drift of the host spreads over all
        for label, results in windows.items():
            if label == "no probe":
                results.append(throughput(2.0))
                continue
            request(base, "p1", line_of("HOT"), 100 if label.endswith(" 100") else 1000)
            agent.load(base, agent.VERSION)
            if status(base, "p1")["state"] != "Armed":
                sys.exit(f"not armed: {status(base, 'p1')}")
            passes = throughput(2.0)
            results.append(passes)
            probe = next(iter(agent._probes.values()))
            calls.setdefault(label, []).append((int(passes * 2 * 1000), probe.calls, probe.captured))
            stop(base, "p1")
    plain = statistics.median(windows["no probe"])
    for label, results in windows.items():
        middle = statistics.median(results)
        print(
            f"hot loop, {label}: median {middle:,.0f} passes/s ({(middle / plain - 1) * 100:+.1f}%), "
            f"windows {min(results):,.0f} to {max(results):,.0f}"
        )
    for label, rows in calls.items():
        for executed, called, captured in rows:
            print(f"  {label}: line ran {executed:,} times in 2 s, probe calls {called}, captures {captured}")

    for extra in (0, 1_000_000, 3_000_000):
        ballast = [[number] for number in range(extra)]
        functions = [types.FunctionType(hot.__code__, {}) for _ in range(extra // 100)]
        gc.collect()
        installs = []
        for attempt in range(3):
            probe_id = f"p{attempt + 10}"
            request(base, probe_id, line_of("CAPTURED"), 1000)
            agent._attempts.clear()
            agent.load(base, agent.VERSION)
            installs.append(status(base, probe_id)["installMs"])
            stop(base, probe_id)
        print(f"install among {len(gc.get_objects()):,} tracked objects: installMs {installs}")
        del ballast, functions
    os.rmdir(base)


if __name__ == "__main__":
    main()
